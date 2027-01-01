"""The CLI Cockpit server: `hq desk`.

Listens on 127.0.0.1 only. `hq desk` opens a one-time link (?c=, good for a minute) that gives the page a
random key as a cookie; every request and socket must carry it and come from the page's own origin, because
any website open in the browser could otherwise talk to this port. The key itself (~/.hq/desk-key) is never
printed, logged or put in a link hq shows; a link with it (?t=) still opens the page.

  GET  /                 the page
  GET  /api/state        everything the page shows (the same state as `hq state`, plus colors and windows)
  GET  /api/lines        the last lines of a background session's screen, for agent cards
  GET  /api/commands     the page's command list, typed, with live choices (?voice=1: only what voice may run)
  POST /api/act          the person's actions: answer, lid mode, let the Mac sleep, resume, bring here, show in Terminal,
                         done, stop, reopen, track, start, close out, wake, open or close a shell
  WS   /ws               state, pushed every 2 seconds; the page sends its command schema on connect
  WS   /ws/term          one window's terminal: output out, keystrokes and resizes in
  WS   /ws/voice         voice: transcripts and the page's view in, dictation and commands out (hq/voice)
  GET  /api/message      one message as the msg_send call it stands for (the message view's tool input and result)
  POST /api/resource     a resource the message view reads (its own HTML, a message's attachment), from hq's MCP

The rail shows each message with hq's MCP Apps view (hq/apps/message.html); the page is its host
(static/apphost.js). The view runs in the spec's sandbox proxy, served by a second listener on port + 1
that serves nothing else (GET /sandbox): another origin, reached at the other loopback name, so the view
never gets the key, the page or the API.

The server speaks as the person (HQ_ADDRESS is their handle). The work itself lives in Claude Code and the hq log, so
closing the page or stopping the server stops nothing; opening it again rebuilds everything.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pyte
from aiohttp import WSMsgType, web

from .. import address as addr
from .. import actions, bus, core, doorbell, harness, housekeep, mcp, projects, seat, stall, state, sweep, terminal
from ..core import HQError
from . import commands as commands_mod
from .terms import Terms

STATIC = Path(__file__).parent / "static"
COOKIE = "hq_desk"
PUSH_EVERY = 2.0
SWEEP_EVERY = 30.0          # how often members left hanging get their ask filed (hq/sweep.py)
STALL_EVERY = 60.0          # how often stalled orchestrations' leads may be reminded (hq/stall.py)
TIMELINE_KINDS = {"message", "progress", "status", "ask", "pause", "wake", "done", "orch.member", "orch.remove",
                  "orch.end", "orch.go", "stall", "member.continued"}


def desk_file() -> Path:
    return core.home() / "desk.json"


def _key() -> str:
    """The cockpit's key, kept across restarts so an open page keeps working (owner-only file)."""
    path = core.home() / "desk-key"
    try:
        key = path.read_text().strip()
        if len(key) >= 32:
            return key
    except OSError:
        pass
    key = secrets.token_urlsafe(32)
    _write_private(path, key)
    return key


def _write_private(path: Path, text: str) -> None:
    """Write `text` to `path` owner-only from the first byte (a temp file made 0600, then moved into place)."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def _same(given: str | None, expected: str) -> bool:
    return given is not None and secrets.compare_digest(given.encode(), expected.encode())


LOGIN_TTL = 60                      # seconds a one-time login link works


def _login_file() -> Path:
    return core.home() / "desk-login"


def address(current: dict) -> str:
    """A running desk's page address, without any key (desk.json from an older hq kept the key in its url)."""
    return f"http://127.0.0.1:{current['port']}/"


def login_link(current: dict) -> str:
    """A link that signs the browser in once, within LOGIN_TTL seconds, so the long-lived key is never in a URL,
    a browser's history, a log or a transcript. Only the code's hash is kept (owner-only file)."""
    code = secrets.token_urlsafe(24)
    record = json.dumps({"sha256": hashlib.sha256(code.encode()).hexdigest(), "expires": time.time() + LOGIN_TTL})
    fd = os.open(_login_file(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(record)
    return f"{address(current)}?c={code}"


def _take_login(code: str) -> bool:
    """True once for a live one-time code; the code is used up either way it matches."""
    path = _login_file()
    try:
        record = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    if not isinstance(record, dict) or not secrets.compare_digest(
            str(record.get("sha256", "")), hashlib.sha256(code.encode()).hexdigest()):
        return False
    path.unlink(missing_ok=True)
    return time.time() <= float(record.get("expires", 0))


def running() -> dict | None:
    """The desk already running on this Mac, if any. A desk.json left by a dead desk is removed."""
    try:
        info = json.loads(desk_file().read_text())
    except (OSError, ValueError):
        return None
    try:
        os.kill(info["pid"], 0)
        return info
    except PermissionError:          # alive, under another user
        return info
    except (OSError, KeyError, TypeError):
        desk_file().unlink(missing_ok=True)
        return None


class Desk:
    def __init__(self, port: int):
        self.port = port
        self.token = _key()
        self.origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
        self.terms = Terms()
        self.watchers: set[web.WebSocketResponse] = set()
        self.notes: list[dict] = []             # things that happened outside a request (a session brought over)
        self.lines: dict[str, tuple[float, list[str]]] = {}
        self.sessions: list[harness.Session] = []
        self.last_state: dict | None = None         # the latest state built, for voice commands
        self.voice = None                           # hq.voice Resolver, made on the first voice socket
        self.commands: list[dict] | None = None     # the page's command schema, sent when it connects
        # The page's files as served by this server; a page holding older ones reloads itself.
        self.build = hashlib.sha1(b"".join(p.read_bytes() for p in sorted(STATIC.rglob("*")) if p.is_file())).hexdigest()[:12]

    @property
    def url(self) -> str:
        """The page's address, without its key: safe to print and log."""
        return f"http://127.0.0.1:{self.port}/"

    # ----- State ---------------------------------------------------------------

    def build_state(self) -> dict:
        snap = state.snapshot()
        self.sessions = snap.sessions
        self.log_changes(snap.sessions)
        data = state.state(include_finished=True, snap=snap)
        by_id = {s.session: s for s in snap.sessions}
        # Finished ones carry their full detail too, so the page can open them.
        at = core.now()
        data["finished"] = [state.orch_json(snap, snap.orchs[f["id"]], at) for f in data["finished"]]
        for o in data["orchestrations"] + data["finished"]:
            for m in o["members"]:
                live = by_id.get(m["session"]) if m["session"] else None
                m["live"] = _live_json(live)
                if m.get("cwd") is None and live is not None:
                    m["cwd"] = live.cwd
            o["timeline"] = _timeline(snap.events, o["id"])
            o["lead_project"] = addr.split(o["lead"])[0]
        for s in data["sessions"]:
            s["project"] = projects.of_folder(s["cwd"])
            if s["kind"] == "background" and "attach" not in harness.adapter(s["harness"]).can:
                s["attachable"] = False
                s["failed"] = s["raw_state"] == "blocked"
            if s["kind"] != "background":
                s["host"] = terminal.host_name(s["handle"])
        data["colors"] = {}
        for s in data["sessions"]:     # sessions first: the palette's first, most distinct colors go to repos in use
            if s["project"] and s["project"] not in data["colors"]:
                c = projects.color(s["project"])
                data["colors"][s["project"]] = {"bg": c["bg"], "fg": c["fg"], "cursor": c["cursor"]}
        data["harnesses"] = _harnesses()
        data["projects"] = projects.known()
        for p in data["projects"]:
            data["colors"].setdefault(p["repo"], {"bg": p["bg"], "fg": p["fg"], "cursor": p["cursor"]})
        data["shells"] = [{**w, "project": projects.of_folder(w["cwd"])} for w in self.terms.shells()]
        data["bringing"] = list(seat.pending(snap.events))
        data["notes"] = self.notes[-5:]
        data["human"] = addr.HUMAN
        data["build"] = self.build
        self.last_state = data
        return data

    def log_changes(self, sessions: list[harness.Session]) -> None:
        """Every change in a Terminal session's state, with the harness's own words, to
        ~/.hq/logs/session-states.jsonl: a card that showed Idle while its agent worked can be checked
        against what the harness said at that moment."""
        seen = getattr(self, "seen_states", {})
        lines = []
        for s in sessions:
            if s.kind == "background":
                continue
            now = (s.state, s.process, s.raw_state)
            if seen.get(s.session) != now:
                lines.append(json.dumps({"ts": core.iso(core.now()), "session": s.session, "name": s.name,
                                         "state": s.state, "process": s.process, "raw": s.raw_state}))
            seen[s.session] = now
        self.seen_states = seen
        if lines:
            folder = core.home() / "logs"
            folder.mkdir(exist_ok=True)
            with (folder / "session-states.jsonl").open("a") as f:
                f.write("\n".join(lines) + "\n")

    def check_bringing(self) -> None:
        """A Terminal session asked to come here (by the person or an agent) comes over once it has exited there."""
        for text in seat.finish_brings(self.sessions):
            self.notes.append({"ts": core.iso(core.now()), "text": text})

    def last_lines(self, session_id: str, count: int = 3) -> list[str]:
        cached = self.lines.get(session_id)
        if cached and time.monotonic() - cached[0] < 5:
            return cached[1]
        live = next((s for s in self.sessions if s.session == session_id), None)
        lines: list[str] = []
        if live is not None and live.kind == "background":
            try:
                adapter = harness.adapter(live.harness)
                if "logs" in adapter.can:
                    argv = adapter.command("logs", handle=live.handle, session=live.session)
                    raw = subprocess.run(argv, capture_output=True, timeout=10, stdin=subprocess.DEVNULL).stdout
                    lines = _screen_lines(raw, count)
                else:                       # no screen to read: its last words instead
                    said = harness.last_reply(live)
                    lines = [l for l in (said[1] if said else "").splitlines() if l.strip()][-count:]
            except (OSError, subprocess.SubprocessError, HQError):
                pass
        self.lines[session_id] = (time.monotonic(), lines)
        return lines

    # ----- Actions -------------------------------------------------------------

    def act(self, name: str, a: dict):
        """The person's actions are hq/actions.py's; only the desk's own shell windows are handled here."""
        if name == "shell.open":
            raise HQError("shell.open runs on the event loop")           # handled in api_act
        if name == "window.close":
            self.terms.close(a["window"])
            return {}
        return actions.run(name, a)


def _harnesses() -> list[dict]:
    """The harnesses hq lists, what people call them, and whether one can be launched here (its CLI installed)."""
    from .. import models
    out = []
    for name in harness.enabled():
        try:
            a = harness.adapter(name)
        except HQError:
            continue
        out.append({"name": name, "title": harness.title(name), "default": name == harness.default(),
                    "leads": models.choices(name, True), "workers": models.choices(name, False),
                    "modes": list(getattr(a, "p", {}).get("permission_modes", {})),
                    "launch": "launch" in a.can and bool(shutil.which(getattr(a, "binary", [name])[0]))})
    return out


def _live_json(live: harness.Session | None) -> dict | None:
    if live is None:
        return None
    adapter = harness.adapter(live.harness)
    return {"kind": live.kind, "handle": live.handle, "cwd": live.cwd, "name": live.name, "process": live.process,
            "failed": live.raw_state == "blocked",
            "context": adapter.context_tokens(live.session) if hasattr(adapter, "context_tokens") else None,
            "prompt": harness.first_prompt(live), "attachable": live.kind == "background" and "attach" in adapter.can,
            "host": None if live.kind == "background" else terminal.host_name(live.handle)}


def _timeline(events: list[dict], oid: str, limit: int = 80) -> list[dict]:
    rows, joined = [], set()
    for e in events:
        if e.get("orch") != oid or e.get("kind") not in TIMELINE_KINDS:
            continue
        kind = e["kind"]
        if kind == "orch.member":
            if e["address"] in joined:
                continue                     # a later record of the same member (its session), not a join
            joined.add(e["address"])
        elif kind == "orch.remove":
            joined.discard(e["address"])     # added again later is a join
        if kind == "message":
            label, text = ("ANSWER" if e.get("answers") else "DISMISSED" if e.get("dismisses") else "MSG"), e.get("title", "")
        elif kind == "progress":
            label, text = "PROGRESS", f"{e['pct']}% · {e.get('note') or ''}"
        elif kind == "orch.member":
            label, text = "JOINED", f"{e['address']} ({e.get('role')})"
        elif kind == "member.continued":
            label = "TRANSFER"
            text = (f"{e['address']} · {e.get('source', '')} {e['previous']} → "
                    f"{e.get('harness', '')} {e['session']}")
        elif kind == "orch.remove":
            label, text = "REMOVED", f"{e['address']}: {e.get('summary', '')}"
        elif kind == "orch.end":
            label, text = "FINISHED", e.get("summary", "")
        elif kind == "orch.go":
            label, text = "STARTED", f"{addr.NAME} pressed Start"
        else:
            label = kind.upper()
            text = e.get("note") or e.get("question") or e.get("reason") or e.get("summary") or e.get("to", "")
        rows.append({"seq": e["seq"], "ts": e["ts"], "kind": label, "from": e.get("from"),
                     "to": e.get("to") if kind in ("message", "ask", "wake") else None, "text": text,
                     "view": label == "MSG"})      # shown with the message view (hq/apps/message.html)
    return rows[-limit:]


_RULE = re.compile(r"^\s*[─━]{20,}")


def _screen_lines(raw: bytes, count: int) -> list[str]:
    """Replay a session's recent output on a virtual screen and keep the last lines above Claude
    Code's input box (the box sits between two horizontal rules at the bottom)."""
    screen = pyte.Screen(160, 50)
    stream = pyte.ByteStream(screen)
    try:
        stream.feed(raw[-400_000:])
    except Exception:          # a malformed sequence must not cost the card its other lines
        pass
    rows = [r.rstrip() for r in screen.display]
    rules = [i for i, r in enumerate(rows) if _RULE.match(r)]
    if len(rules) >= 2:
        rows = rows[:rules[-2]]
    return [r for r in rows if r.strip()][-count:]


# ----- HTTP ---------------------------------------------------------------------


def make_app(desk: Desk) -> web.Application:
    @web.middleware
    async def guard(request: web.Request, handler):
        if request.path == "/" and (_same(request.query.get("t"), desk.token)
                                    or ("c" in request.query and _take_login(request.query["c"]))):
            resp = web.Response(status=302, headers={"Location": "/"})
            resp.set_cookie(COOKIE, desk.token, httponly=True, samesite="Strict", path="/")
            return resp
        keyed = (_same(request.cookies.get(COOKIE), desk.token)
                 or _same(request.headers.get("Authorization"), f"Bearer {desk.token}"))
        if not keyed:
            return web.Response(status=401, text="Open CLI Cockpit with `hq desk`: its link carries the key.\n")
        origin = request.headers.get("Origin")
        if origin is not None and origin not in desk.origins:
            return web.Response(status=403, text="wrong origin\n")
        if request.method == "POST" and origin is None and "Authorization" not in request.headers:
            return web.Response(status=403, text="missing origin\n")
        return await handler(request)

    async def index(request):
        # Each script and stylesheet URL carries the build, so a reload after an update fetches the new
        # files instead of the browser's cached ones.
        page = re.sub(r'((?:src|href)="/static/[^"?]+)"', rf'\1?v={desk.build}"', (STATIC / "index.html").read_text())
        # The person's actions (hq/actions.py) reach the page in the page itself, before app.js reads them.
        listed = json.dumps(actions.schema(), ensure_ascii=False).replace("</", "<\\/")
        page = page.replace('<script src="/static/app.js', f'<script>window.HQ_ACTIONS={listed};'
                                                          f'window.HQ_SANDBOX_PORT={desk.port + 1}</script>\n'
                                                          '<script src="/static/app.js', 1)
        return web.Response(text=page, content_type="text/html", headers={"Cache-Control": "no-store"})

    async def api_state(request):
        data = await asyncio.to_thread(desk.build_state)
        return web.json_response(data)

    async def api_lines(request):
        sid = request.query.get("session", "")
        return web.json_response({"session": sid, "lines": await asyncio.to_thread(desk.last_lines, sid)})

    async def api_act(request):
        try:
            body = await request.json()
            name, args = body["name"], body.get("args") or {}
            if name == "shell.open":
                term = desk.terms.shell(str(args.get("cwd") or os.path.expanduser("~")))
                result = {"window": term.wid}
            else:
                result = await asyncio.to_thread(desk.act, name, args)
        except HQError as exc:
            return web.json_response({"ok": False, "error": str(exc)})
        except (KeyError, ValueError, TypeError) as exc:
            return web.json_response({"ok": False, "error": f"bad request: {exc}"}, status=400)
        asyncio.create_task(push(desk))
        return web.json_response({"ok": True, "result": result})

    async def ws_state(request):
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)
        desk.watchers.add(ws)
        try:
            await ws.send_str(json.dumps({"type": "state", "state": await asyncio.to_thread(desk.build_state)}))
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    d = json.loads(msg.data)
                except ValueError:
                    continue
                if isinstance(d, dict) and d.get("type") == "commands":
                    desk.commands = commands_mod.clean(d.get("commands"))
        finally:
            desk.watchers.discard(ws)
        return ws

    async def api_commands(request):
        if desk.commands is None:
            return web.json_response({"ok": False, "error": "the command list comes from the page: open the cockpit once"},
                                     status=503)
        data = desk.last_state or await asyncio.to_thread(desk.build_state)
        voice_only = request.query.get("voice") in ("1", "true")
        return web.json_response({"ok": True, "commands": commands_mod.expand(desk.commands, data, voice_only)})

    async def ws_term(request):
        wid = request.query.get("window", "")
        ws = web.WebSocketResponse(heartbeat=30, max_msg_size=4 * 1024 * 1024)
        await ws.prepare(request)
        try:
            term = await open_term(desk, wid)
        except HQError as exc:
            await ws.send_json({"t": "error", "text": str(exc)})
            await ws.close()
            return ws
        if term.buf:
            await ws.send_bytes(term.replay())
        if not term.alive:
            await ws.send_json({"t": "exit", "code": term.exit_code})
        term.viewers.add(ws)
        session = wid.removeprefix("agent:") if wid.startswith("agent:") else None
        marked = 0.0
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    d = json.loads(msg.data)
                    if d.get("t") == "in":
                        term.write(d["d"].encode("utf-8"))
                        if session and time.monotonic() - marked > 5:      # the person is at this keyboard
                            marked = time.monotonic()
                            await asyncio.to_thread(doorbell.typed, session)
                    elif d.get("t") == "resize":
                        term.resize(int(d["cols"]), int(d["rows"]))
                elif msg.type == WSMsgType.BINARY:
                    term.write(msg.data)
        finally:
            term.viewers.discard(ws)
            term.last_viewed = time.monotonic()
        return ws

    async def ws_voice(request):
        from ..voice import socket as voice_socket       # voice's packages load only when a page uses it
        return await voice_socket.handle(desk, request)

    async def api_message(request):
        try:
            e = bus.find(int(request.query.get("seq", "")), core.events())
        except (ValueError, HQError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=404)
        if e.get("kind") != "message":
            return web.json_response({"ok": False, "error": "not a message"}, status=404)
        return web.json_response({"ok": True, "input": mcp.message_input(e),
                                  "result": {"resultType": "complete", **mcp.message_call(e)}})

    async def api_resource(request):
        try:
            uri = (await request.json())["uri"]
            contents = await asyncio.to_thread(mcp.read_resource, str(uri))
        except mcp.RpcError as exc:
            return web.json_response({"ok": False, "error": {"code": exc.code, "message": str(exc), "data": exc.data}})
        except (KeyError, ValueError, TypeError) as exc:
            return web.json_response({"ok": False, "error": {"code": -32602, "message": f"bad request: {exc}"}}, status=400)
        return web.json_response({"ok": True, "result": {"contents": [contents]}})

    app = web.Application(middlewares=[guard])
    app.router.add_get("/", index)
    app.router.add_get("/api/state", api_state)
    app.router.add_get("/api/lines", api_lines)
    app.router.add_post("/api/act", api_act)
    app.router.add_get("/api/commands", api_commands)
    app.router.add_get("/ws", ws_state)
    app.router.add_get("/ws/term", ws_term)
    app.router.add_get("/ws/voice", ws_voice)
    app.router.add_get("/api/message", api_message)
    app.router.add_post("/api/resource", api_resource)
    app.router.add_static("/static/", STATIC)
    return app


# ----- The message view's sandbox (MCP Apps) ----------------------------------------------

_SOURCE = re.compile(r"^(?:https?://(?:\*\.)?[a-z0-9.-]+(?::\d+)?|blob:|data:)$", re.I)


def view_csp(csp: dict | None) -> str:
    """The Content-Security-Policy for a view, from its resource's _meta.ui.csp, as MCP Apps 2026-01-26
    builds it: the restrictive default, widened only by the domains the resource declares."""
    csp = csp if isinstance(csp, dict) else {}

    def listed(key: str) -> str:
        values = csp.get(key) if isinstance(csp.get(key), list) else []
        return " ".join(v for v in values if isinstance(v, str) and _SOURCE.match(v))
    res, conn = listed("resourceDomains"), listed("connectDomains")
    rules = [
        "default-src 'none'",
        f"script-src 'self' 'unsafe-inline' {res}",
        f"style-src 'self' 'unsafe-inline' {res}",
        f"connect-src {conn or chr(39) + 'none' + chr(39)}",
        f"img-src 'self' data: {res}",
        f"font-src 'self' {res}",
        f"media-src 'self' data: {res}",
        f"frame-src {listed('frameDomains') or chr(39) + 'none' + chr(39)}",
        "object-src 'none'",
        f"base-uri {listed('baseUriDomains') or chr(39) + 'self' + chr(39)}",
    ]
    return "; ".join(" ".join(r.split()) for r in rules)


def make_sandbox_app(port: int) -> web.Application:
    """The second listener: only the sandbox proxy page, framed only by the cockpit's page."""
    page = (STATIC / "sandbox.html").read_text()
    ancestors = f"http://127.0.0.1:{port} http://localhost:{port}"

    async def sandbox(request):
        try:
            csp = json.loads(request.query.get("csp") or "{}")
        except ValueError:
            csp = {}
        return web.Response(text=page, content_type="text/html", headers={
            "Content-Security-Policy": f"{view_csp(csp)}; frame-ancestors {ancestors}",
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    app = web.Application()
    app.router.add_get("/sandbox", sandbox)
    return app


async def open_term(desk: Desk, wid: str):
    term = desk.terms.get(wid)
    if term is not None and (term.alive or term.kind == "shell"):
        return term
    if wid.startswith("agent:"):
        sid = wid.removeprefix("agent:")
        sessions, _ = await asyncio.to_thread(harness.all_sessions)
        live = next((s for s in sessions if s.session == sid), None)
        if live is None:
            raise HQError("that session is not running. Resume it first.")
        if live.kind != "background":
            raise HQError("that session is open in a Terminal tab. Type /exit there and Bring it here.")
        argv = await asyncio.to_thread(harness.adapter(live.harness).attach, live)
        return desk.terms.attach(sid, argv, live.cwd, live.name)
    raise HQError(f"no window {wid!r}.")


async def push(desk: Desk) -> None:
    if not desk.watchers:
        return
    data = await asyncio.to_thread(desk.build_state)
    await asyncio.to_thread(desk.check_bringing)
    text = json.dumps({"type": "state", "state": data})
    for ws in list(desk.watchers):
        try:
            await ws.send_str(text)
        except (ConnectionError, RuntimeError):
            desk.watchers.discard(ws)


async def pusher(desk: Desk) -> None:
    swept = pinged = 0.0
    while True:
        try:
            if time.monotonic() - swept >= SWEEP_EVERY:
                swept = time.monotonic()
                await asyncio.to_thread(sweep.hanging)
            if time.monotonic() - pinged >= STALL_EVERY:
                pinged = time.monotonic()
                for text in await asyncio.to_thread(stall.ping):
                    desk.notes.append({"ts": core.iso(core.now()), "text": text})
            if desk.watchers or seat.pending():
                if not desk.watchers:
                    await asyncio.to_thread(lambda: (desk.build_state(), desk.check_bringing()))
                else:
                    await push(desk)
            for text in await asyncio.to_thread(doorbell.ring_quiet):    # rings waiting for a session to go quiet
                desk.notes.append({"ts": core.iso(core.now()), "text": text})
        except Exception as exc:          # one bad refresh must not stop the cockpit
            print(f"[desk] refresh failed: {exc!r}", flush=True)
        await asyncio.sleep(PUSH_EVERY)


async def housekeeper(desk: Desk) -> None:
    """Housekeeping (hq/housekeep.py) every housekeep.every, beside the refresh: its model turn takes seconds
    and must not hold up the page."""
    while True:
        try:
            for text in await asyncio.to_thread(housekeep.tick):
                desk.notes.append({"ts": core.iso(core.now()), "text": f"housekeeping: {text}"})
        except Exception as exc:
            print(f"[desk] housekeeping failed: {exc!r}", flush=True)
        await asyncio.sleep(STALL_EVERY)


def open_in_browser(url: str) -> None:
    """A Chrome app window (no tab bar, Cmd shortcuts reach the page), else the default browser."""
    if Path("/Applications/Google Chrome.app").exists():
        subprocess.Popen(["open", "-na", "Google Chrome", "--args", f"--app={url}"])
    else:
        subprocess.Popen(["open", url])


def serve(port: int) -> None:
    """Run the server in this process until it is stopped. `hq desk` runs this as a job (hq/service.py)."""
    os.environ["HQ_ADDRESS"] = addr.HUMAN          # the desk acts for the person
    desk = Desk(port)

    async def main():
        app = make_app(desk)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", port).start()
        sandbox = web.AppRunner(make_sandbox_app(port))
        await sandbox.setup()
        await web.TCPSite(sandbox, "127.0.0.1", port + 1).start()
        _write_private(desk_file(), json.dumps({"url": desk.url, "port": port, "pid": os.getpid()}))   # no key here
        print(f"[{core.iso(core.now())}] CLI Cockpit: {desk.url} (pid {os.getpid()})", flush=True)
        task = asyncio.create_task(pusher(desk))
        keeper = asyncio.create_task(housekeeper(desk))
        stopped = asyncio.Event()                  # `hq service stop|restart desk` sends SIGTERM
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stopped.set)
        try:
            await stopped.wait()
        finally:
            task.cancel()
            keeper.cancel()
            desk.terms.close_all()
            await runner.cleanup()
            await sandbox.cleanup()

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    finally:
        try:
            if json.loads(desk_file().read_text()).get("pid") == os.getpid():
                desk_file().unlink()
        except (OSError, ValueError):
            pass
