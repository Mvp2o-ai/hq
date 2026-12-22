"""The CLI Cockpit server: `hq desk`.

Listens on 127.0.0.1 only. The link `hq desk` opens carries a random key; the page keeps it as a
cookie, and every request and socket must carry it and come from the page's own origin, because any
website open in the browser could otherwise talk to this port.

  GET  /                 the page
  GET  /api/state        everything the page shows (the same state as `hq state`, plus colors and windows)
  GET  /api/lines        the last lines of a background session's screen, for agent cards
  GET  /api/commands     the page's command list, typed, with live choices (?voice=1: only what voice may run)
  POST /api/act          the person's actions: answer, lid mode, let the Mac sleep, resume, bring here, show in Terminal,
                         done, stop, reopen, track, start, close out, wake, open or close a shell
  WS   /ws               state, pushed every 2 seconds; the page sends its command schema on connect
  WS   /ws/term          one window's terminal: output out, keystrokes and resizes in
  WS   /ws/voice         voice: transcripts and the page's view in, dictation and commands out (hq/voice)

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
import signal
import subprocess
import time
from pathlib import Path

import pyte
from aiohttp import WSMsgType, web

from .. import address as addr
from .. import awake, core, harness, human, intake, launch, projects, seat, state, terminal, verbs
from ..core import HQError, parse_duration
from . import commands as commands_mod
from .terms import Terms

STATIC = Path(__file__).parent / "static"
COOKIE = "hq_desk"
PUSH_EVERY = 2.0
TIMELINE_KINDS = {"message", "progress", "status", "ask", "pause", "wake", "done", "orch.member", "orch.end",
                  "orch.go"}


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
    path.write_text(key)
    path.chmod(0o600)
    return key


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
        return f"http://127.0.0.1:{self.port}/?t={self.token}"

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
            if s["kind"] != "background":
                s["host"] = terminal.host_name(s["handle"])
        data["colors"] = {}
        for s in data["sessions"]:     # sessions first: the palette's first, most distinct colors go to repos in use
            if s["project"] and s["project"] not in data["colors"]:
                c = projects.color(s["project"])
                data["colors"][s["project"]] = {"bg": c["bg"], "fg": c["fg"], "cursor": c["cursor"]}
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
                argv = harness.adapter(live.harness).command("logs", handle=live.handle, session=live.session)
                raw = subprocess.run(argv, capture_output=True, timeout=10, stdin=subprocess.DEVNULL).stdout
                lines = _screen_lines(raw, count)
            except (OSError, subprocess.SubprocessError, HQError):
                pass
        self.lines[session_id] = (time.monotonic(), lines)
        return lines

    # ----- Actions -------------------------------------------------------------

    def act(self, name: str, a: dict):
        if name == "ask.answer":
            rec, notes = verbs.answer(int(a["ask"]), str(a["text"]))
            return {"message": rec["seq"], "notes": notes}
        if name == "ask.dismiss":
            rec, notes = verbs.dismiss(int(a["ask"]), str(a.get("note") or ""))
            return {"message": rec["seq"], "notes": notes}
        if name == "lid.set":
            return awake.set_lid(bool(a["on"]), addr.HUMAN)       # on raises the person's fingerprint dialog
        if name == "awake.sleep":
            return {"released": awake.release_all(addr.HUMAN)}
        if name == "session.resume":
            return {"resumed": seat.resume(a["session"], None, a.get("cwd"), a.get("harness"))}
        if name == "session.bring":
            return {"waiting": a["session"], "note": seat.bring(a["session"], by=addr.HUMAN)}
        if name == "member.seat":
            o, m, notes = seat.seat(str(a["session"]), a["orch"], replace=a.get("replace") or None, by=addr.HUMAN)
            return {"orch": o.id, "member": m.address, "notes": notes}
        if name == "orch.done":
            return {"orch": human.orch_done(a["orch"], str(a.get("summary") or "")).id}
        if name == "orch.reopen":
            return {"orch": human.orch_reopen(a["orch"]).id}
        if name == "orch.go":
            return {"notes": intake.go(a["orch"], addr.HUMAN)}
        if name == "member.done":
            human.member_done(a["orch"], a["member"])
            return {}
        if name == "member.stop":
            return {"notes": verbs.stop_member(a["member"], a["orch"], by=addr.HUMAN)}
        if name in ("session.stop", "session.done"):
            ids = a.get("sessions") or ([a["session"]] if a.get("session") else [])
            if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
                raise HQError("sessions is a list of session ids.")
            return {"stopped": human.stop(ids)}
        if name == "session.reopen":
            human.reopen_session(a["session"])
            return {"resumed": a["session"]}
        if name == "session.track":
            o = human.track(a["session"])
            return {"orch": o.id, "lead": o.lead}
        if name == "session.show":
            sessions, _ = harness.all_sessions()
            live = next((s for s in sessions if s.session == a["session"]), None)
            if live is None or live.kind == "background":
                raise HQError("that session runs in the background: open it here.")
            note = terminal.show(live.handle)                       # an interactive session's handle is its pid
            return {"shown": a["session"], "notes": [note]}
        if name == "session.bring.cancel":
            seat.unbring(a["session"], by=addr.HUMAN)
            return {}
        if name == "orch.start":
            known = {p["repo"]: p for p in projects.known()}
            if a.get("lead") not in known:
                raise HQError(f"pick a lead project from the list ({a.get('lead')!r} is not a repo hq has found).")
            o, live = launch.start_with_lead(
                str(a["title"]), str(a["description"]), known[a["lead"]],
                [known[r] for r in a.get("members", []) if r in known], addr.HUMAN,
                parse_duration(a.get("maxWait") or "1h"), a.get("harness") or None,
                a.get("permissionMode") or None)
            return {"orch": o.id, "lead": o.lead, "session": live.session}
        if name == "orch.closeout":
            return {"notes": verbs.closeout(a["orch"], addr.HUMAN)}
        if name == "orch.wake":
            return {"notes": verbs.wake(a["orch"])}
        if name == "shell.open":
            raise HQError("shell.open runs on the event loop")           # handled in api_act
        if name == "window.close":
            self.terms.close(a["window"])
            return {}
        raise HQError(f"no action {name!r}.")


def _live_json(live: harness.Session | None) -> dict | None:
    if live is None:
        return None
    return {"kind": live.kind, "handle": live.handle, "cwd": live.cwd, "name": live.name,
            "prompt": harness.first_prompt(live), "attachable": live.kind == "background",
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
        if kind == "message":
            label, text = ("ANSWER" if e.get("answers") else "DISMISSED" if e.get("dismisses") else "MSG"), e.get("title", "")
        elif kind == "progress":
            label, text = "PROGRESS", f"{e['pct']}% · {e.get('note') or ''}"
        elif kind == "orch.member":
            label, text = "JOINED", f"{e['address']} ({e.get('role')})"
        elif kind == "orch.end":
            label, text = "FINISHED", e.get("summary", "")
        elif kind == "orch.go":
            label, text = "STARTED", f"{addr.NAME} pressed Start"
        else:
            label = kind.upper()
            text = e.get("note") or e.get("question") or e.get("reason") or e.get("summary") or e.get("to", "")
        rows.append({"seq": e["seq"], "ts": e["ts"], "kind": label, "from": e.get("from"),
                     "to": e.get("to") if kind in ("message", "ask", "wake") else None, "text": text})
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
        if request.path == "/" and request.query.get("t") == desk.token:
            resp = web.Response(status=302, headers={"Location": "/"})
            resp.set_cookie(COOKIE, desk.token, httponly=True, samesite="Strict", path="/")
            return resp
        keyed = (request.cookies.get(COOKIE) == desk.token
                 or request.headers.get("Authorization") == f"Bearer {desk.token}")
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
            await ws.send_bytes(bytes(term.buf))
        if not term.alive:
            await ws.send_json({"t": "exit", "code": term.exit_code})
        term.viewers.add(ws)
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    d = json.loads(msg.data)
                    if d.get("t") == "in":
                        term.write(d["d"].encode("utf-8"))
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

    app = web.Application(middlewares=[guard])
    app.router.add_get("/", index)
    app.router.add_get("/api/state", api_state)
    app.router.add_get("/api/lines", api_lines)
    app.router.add_post("/api/act", api_act)
    app.router.add_get("/api/commands", api_commands)
    app.router.add_get("/ws", ws_state)
    app.router.add_get("/ws/term", ws_term)
    app.router.add_get("/ws/voice", ws_voice)
    app.router.add_static("/static/", STATIC)
    return app


async def open_term(desk: Desk, wid: str):
    term = desk.terms.get(wid)
    if term is not None and (term.alive or term.kind == "shell"):
        return term
    if wid.startswith("claude:"):
        sid = wid.removeprefix("claude:")
        sessions, _ = await asyncio.to_thread(harness.all_sessions)
        live = next((s for s in sessions if s.session == sid), None)
        if live is None:
            raise HQError("that session is not running. Resume it first.")
        if live.kind != "background":
            raise HQError("that session is open in a Terminal tab. Type /exit there and Bring it here.")
        argv = harness.adapter(live.harness).command("attach", handle=live.handle, session=live.session)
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
    while True:
        try:
            if desk.watchers or seat.pending():
                if not desk.watchers:
                    await asyncio.to_thread(lambda: (desk.build_state(), desk.check_bringing()))
                else:
                    await push(desk)
        except Exception as exc:          # one bad refresh must not stop the cockpit
            print(f"[desk] refresh failed: {exc!r}", flush=True)
        await asyncio.sleep(PUSH_EVERY)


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
        desk_file().write_text(json.dumps({"url": desk.url, "port": port, "pid": os.getpid(), "token": desk.token}))
        desk_file().chmod(0o600)
        print(f"[{core.iso(core.now())}] CLI Cockpit: {desk.url} (pid {os.getpid()})", flush=True)
        task = asyncio.create_task(pusher(desk))
        stopped = asyncio.Event()                  # `hq service stop|restart desk` sends SIGTERM
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stopped.set)
        try:
            await stopped.wait()
        finally:
            task.cancel()
            desk.terms.close_all()
            await runner.cleanup()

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
