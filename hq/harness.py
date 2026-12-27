"""Harnesses: how hq lists, launches, resumes and stops an agent CLI's sessions.

A harness is a profile, hq/harnesses/<name>.toml (~/.hq/harnesses/<name>.toml adds one or replaces a
shipped one): the CLI's commands as argument templates, how to read its session list, and what it can
do (`can`). hq checks what a harness can do, never its name. One adapter, Managed, runs any profile
whose CLI keeps its own background sessions (style "managed"); a CLI that only runs inside a terminal
needs a "hosted" adapter, built with the first harness that needs one. Nothing outside this module
runs a harness's CLI.

Argument templates: "{x}" inside an argument is replaced by a value; an argument that is only "{x?}"
is dropped when x is empty; one that is only "{x...}" splices in a list.

Which harnesses are on, and which one hq uses when nobody says: [harnesses] in config.toml.
"""
from __future__ import annotations

import fcntl
import glob
import json
import os
import re
import signal
import struct
import subprocess
import termios
import time
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol

from . import config, core
from .core import HQError

# Harness words mapped to the cockpit's states (design/cockpit.html: working, blocked, idle, ...).
# Claude's background "done" means its turn finished, not that the agent stood down.
STATE_WORDS = {"busy": "working", "working": "working", "running": "working",
               "blocked": "blocked", "waiting": "blocked", "idle": "idle", "done": "idle"}
_TOKEN = re.compile(r"^\{(\w+)(\?|\.\.\.)\}$")
_VALUE = re.compile(r"\{(\w+)\}")


@dataclass
class Session:
    harness: str
    session: str           # the conversation id: what resume takes
    handle: str            # what attach / stop take (Claude's short id or pid)
    cwd: str
    name: str
    kind: str              # background or interactive
    raw_state: str
    started: float | None = None
    process: str | None = None  # what its process does now (busy, idle, waiting); "" when none runs; None when the harness does not say

    @property
    def state(self) -> str:
        return STATE_WORDS.get(self.raw_state, self.raw_state or "idle")

    def to_json(self) -> dict:
        return {**asdict(self), "state": self.state}


class Adapter(Protocol):
    name: str
    can: set[str]

    def sessions(self) -> list[Session]: ...
    def launch(self, cwd: str, name: str, env: dict[str, str], prompt: str,
               worktree: str | None = None, permission_mode: str | None = None) -> Session: ...
    def resume(self, session: str, prompt: str | None, cwd: str | None) -> str | None: ...
    def stop(self, session: Session) -> None: ...
    def remove(self, session: Session) -> None: ...
    def ring(self, session: Session, prompt: str) -> str | None: ...
    def delivers(self, session: Session) -> bool: ...
    def restarts(self, session: Session) -> bool: ...
    def restart(self, session: Session, prompt: str) -> None: ...
    def transcript(self, session: str) -> Path | None: ...
    def run_turn(self, prompt: str, cwd: str, model: str | None, tools: list[str], env: dict[str, str]) -> str: ...
    def command(self, verb: str, **values) -> list[str]: ...


def fill(template: list[str], values: dict) -> list[str]:
    out: list[str] = []
    for arg in template:
        whole = _TOKEN.match(arg)
        if whole:
            value = values.get(whole.group(1))
            if whole.group(2) == "...":
                out += [str(v) for v in value or []]
            elif value:
                out.append(str(value))
            continue

        def one(m: re.Match) -> str:
            if m.group(1) not in values:
                raise HQError(f"the harness template {arg!r} needs {m.group(1)!r}.")
            return str(values[m.group(1)])
        out.append(_VALUE.sub(one, arg))
    return out


def _first(row: dict, keys: list[str] | str | None):
    for key in [keys] if isinstance(keys, str) else keys or []:
        if row.get(key) not in (None, ""):
            return row[key]
    return None


def _state(row: dict, rules: list[str]) -> str:
    """The first rule that matches: "field=value" when the row has that value, else "field" when set."""
    for rule in rules:
        field, _, value = rule.partition("=")
        if value and row.get(field) == value:
            return value
        if not value and row.get(field):
            return str(row[field])
    return ""


class Managed:
    """Any CLI that runs and lists its own background sessions, driven by its profile."""

    def __init__(self, profile: dict):
        self.p = profile
        self.name = profile["name"]
        self.can = set(profile.get("can", []))
        binary = profile.get("binary", self.name)
        self.binary = [binary] if isinstance(binary, str) else list(binary)

    def command(self, verb: str, **values) -> list[str]:
        template = self.p.get("commands", {}).get(verb)
        # a capability covers its commands: "mcp" allows mcp_add, mcp_remove and mcp_get
        if template is None or (verb not in self.can and verb.split("_", 1)[0] not in self.can):
            raise HQError(f"{self.name} cannot {verb}.")
        return [*self.binary, *fill(template, values)]

    def run(self, verb: str, cwd: str | None = None, timeout: float = 30, env: dict | None = None,
            **values) -> str:
        """Run one of the profile's commands; HQError when it fails."""
        return self._run(verb, cwd, timeout, env, **values)

    def _run(self, verb: str, cwd: str | None = None, timeout: float = 30, env: dict | None = None,
             **values) -> str:
        return self._run_argv(verb, self.command(verb, **values), cwd, timeout, env)

    def _run_argv(self, verb: str, argv: list[str], cwd: str | None, timeout: float, env: dict | None = None) -> str:
        try:
            # No stdin: hq never types to a CLI, and some fail when handed a terminal as input.
            out = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                                 env={**os.environ, **env} if env else None, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as exc:
            raise HQError(f"{self.name} {verb} failed: {exc}") from exc
        if out.returncode != 0:
            raise HQError(f"{self.name} {verb} exited {out.returncode}: {(out.stderr or out.stdout).strip()[:400]}")
        return out.stdout

    def sessions(self) -> list[Session]:
        rows = json.loads(self._run("list") or "[]")
        spec = self.p.get("list", {})
        found = []
        for r in rows:
            sid = r.get(spec.get("session", "session"))
            if not sid:
                continue
            started = r.get(spec["started"]) if spec.get("started") else None
            found.append(Session(
                harness=self.name, session=sid, handle=str(_first(r, spec.get("handle")) or sid[:8]),
                cwd=r.get(spec.get("cwd", "cwd")) or "", name=r.get(spec.get("name", "name")) or "",
                kind=r.get(spec.get("kind", "kind")) or "", raw_state=_state(r, spec.get("state", [])),
                started=started / spec.get("started_per_second", 1) if started else None,
                process=str(r.get(spec["process"]) or "") if spec.get("process") else None))
        return found

    def launch(self, cwd: str, name: str, env: dict[str, str], prompt: str,
               worktree: str | None = None, permission_mode: str | None = None) -> Session:
        """Start a background session. `worktree` names the git worktree the CLI makes for it; the
        returned session's cwd is that worktree."""
        options: list[str] = []
        for key, value in (("worktree", worktree), ("permission_mode", permission_mode)):
            if value:
                if key not in self.can:
                    raise HQError(f"{self.name} cannot take a {key.replace('_', ' ')}.")
                options += fill(self.p["options"][key], {key: value})
        out = self._run("launch", cwd=cwd, name=name, env_json=json.dumps(env), options=options, prompt=prompt)
        match = re.search(self.p.get("launch", {}).get("handle_regex", r"$^"), out)
        if match:
            for s in self.sessions():
                if s.handle == match.group(1):
                    return s
        raise HQError(f"launched, but could not find the new session in {self.name}'s list: {out.strip()[:300]}")

    def resume(self, session: str, prompt: str | None, cwd: str | None) -> str | None:
        """Continue a stopped session in the background, with a new prompt or none. Returns the id it runs
        as, when the CLI says. Claude resumes a session that is still running as a copy with a new id: two
        agents on one conversation and one folder. hq never wants that, so a copy is stopped and refused.
        A session that ran outside the background (a Terminal tab, now closed) also comes back under a new
        id, with its whole conversation: nothing runs the old one, so that is the session, and its id is
        returned."""
        out = self._run("resume", cwd=cwd, session=session, prompt=prompt or "")
        match = re.search(self.p.get("launch", {}).get("handle_regex", r"$^"), out)
        if not match or session.startswith(match.group(1)):
            return session if match else None
        listed = self.sessions()
        copy = next((s for s in listed if s.handle == match.group(1)), None)
        still_running = "already running" in out or any(s.session == session and s.process != "" for s in listed)
        if copy is not None and not still_running:
            return copy.session
        if copy is not None:
            self.stop(copy)
        raise HQError(f"{session[:8]} was still running, so {self.name} started a copy ({match.group(1)}); "
                      "hq stopped the copy. Ring the running session instead of resuming it.")

    def transcript(self, session: str) -> Path | None:
        """The file the CLI keeps the conversation in, when its profile says where."""
        pattern = self.p.get("transcript")
        if not pattern or not session:
            return None
        found = glob.glob(os.path.expanduser(pattern.replace("{session}", glob.escape(session))))
        return Path(found[0]) if found else None

    def first_prompt(self, session: str) -> str:
        """What the person (or hq's kickoff) first asked the session: what it is about. "" when unknown."""
        path = self.transcript(session)
        if path is None:
            return ""
        try:
            with path.open() as f:
                for n, line in enumerate(f):
                    if n > 400:
                        break
                    text = _prompt_text(line)
                    if text:
                        return text
        except OSError:
            pass
        return ""

    def context_tokens(self, session: str, tail: int = 512 * 1024) -> int | None:
        """The tokens in a session's context at its latest turn, read from its transcript (`[context]`); None when
        the profile does not say how or no turn has been recorded."""
        spec = self.p.get("context", {})
        path = self.transcript(session)
        if not spec.get("usage") or path is None:
            return None
        try:
            with path.open("rb") as f:
                f.seek(max(0, path.stat().st_size - tail))
                lines = f.read().splitlines()
        except OSError:
            return None
        for line in reversed(lines):
            if b'"usage"' not in line:
                continue
            try:
                usage = json.loads(line)
                for key in spec["usage"]:
                    usage = usage.get(key) if isinstance(usage, dict) else None
            except ValueError:
                continue
            if isinstance(usage, dict):
                return sum(int(usage.get(k) or 0) for k in spec.get("tokens", []))
        return None

    def stop(self, session: Session) -> None:
        self._run("stop", handle=session.handle, session=session.session)

    def remove(self, session: Session) -> None:
        self._run("remove", handle=session.handle, session=session.session)

    def _rings(self, session: Session) -> bool:
        return "ring" in self.can and session.kind in self.p.get("ring", {}).get("kinds", [session.kind])

    def delivers(self, session: Session) -> bool:
        """Its own queue takes a message into this session (`[deliver] running`): one whose process runs,
        working or not. Nothing is restarted."""
        return (self._rings(session) and "deliver" in self.can and bool(self.p.get("deliver", {}).get("running"))
                and session.process != "")

    def restarts(self, session: Session) -> bool:
        """Ringing this running session restarts it (`how = "restart"`), dropping any window attached to it."""
        return session.process != "" and not self.delivers(session) and self.p.get("ring", {}).get("how") == "restart"

    def restart(self, session: Session, prompt: str, timeout: float = 30) -> None:
        """Stop a running session and resume it with a prompt: the ring of last resort. Claude's stop returns
        before the process has ended, and a resume then starts a copy, so this resumes once the session list
        shows no process running it."""
        self.stop(session)
        until = time.monotonic() + timeout
        while any(s.session == session.session and s.process != "" for s in self.sessions()):
            if time.monotonic() > until:
                raise HQError(f"{self.name} did not stop {session.session[:8]} within {timeout:.0f}s; not resumed.")
            time.sleep(0.5)
        self.resume(session.session, prompt, session.cwd or None)

    def ringable(self, session: Session) -> bool:
        """Between turns: no process running, or one sitting idle. A busy process is left to read its mail
        at its next `hq wait`, and one waiting on a person (a permission prompt) is left to the person."""
        if not self._rings(session):
            return False
        if session.process is not None:
            return session.process in ("", "idle")
        return session.state == "idle"

    def ring(self, session: Session, prompt: str) -> str | None:
        """Hand a prompt to a session. Into its own queue when it runs and the harness has one ("queued");
        a resume when no process runs ("resumed"); else, between turns, the profile's ring ("rang", or
        "restarted" for `how = "restart"`). None when it cannot be rung now (it reads its mail at its next
        `hq wait`). HQError when the harness did not take it."""
        if self.delivers(session):
            self.deliver(session, prompt)
            return "queued"
        if not self.ringable(session):
            return None
        if session.process == "":
            self.resume(session.session, prompt, session.cwd or None)
            return "resumed"
        if self.restarts(session):
            self.restart(session, prompt)
            return "restarted"
        self._run("ring", cwd=session.cwd or None, handle=session.handle, session=session.session, prompt=prompt)
        return "rang"

    def deliver(self, session: Session, text: str, timeout: float = 30) -> None:
        """Put text in a running session's own queue (`[deliver]`). With `pty`, the command runs in a
        pseudo-terminal and is detached once the transcript has a line whose fields match `taken`; it is
        a failure when none comes. Without, the command's exit status says."""
        spec = self.p.get("deliver", {})
        values = {"session": session.session, "handle": session.handle, "text": text}
        argv = [*self.binary, *fill(spec["running"], values)]
        if not spec.get("pty"):
            self._run_argv("deliver", argv, session.cwd or None, timeout)
            return
        taken = {k: fill([v], values)[0] if isinstance(v, str) else v for k, v in spec.get("taken", {}).items()}
        path = self.transcript(session.session)
        if path is None or not taken:
            raise HQError(f"{self.name} delivers in a terminal, but hq has no transcript to see it taken.")
        start = path.stat().st_size
        out = _in_pty(argv, session.cwd or None, lambda: _has_line(path, start, taken), timeout)
        if out is not None:
            raise HQError(f"{self.name} did not take the message into {session.session[:8]}: {out[-300:]}")

    def run_turn(self, prompt: str, cwd: str, model: str | None, tools: list[str], env: dict[str, str]) -> str:
        """One headless turn, nothing saved as a session to resume: only the named tools (a listener), or none
        at all (housekeeping reads its prompt and answers). With no tools named the profile must say how to
        turn them off (`options.no_tools`): a CLI's default set is never handed over. model None: the
        profile's [headless] model."""
        option = self.p.get("options", {}).get("tools" if tools else "no_tools")
        if option is None and not tools:
            raise HQError(f"{self.name} cannot run a turn without tools: its profile has no options.no_tools.")
        model = model or self.p.get("headless", {}).get("model")
        if not model:
            raise HQError(f"no model for {self.name}'s headless turn: set [headless] model in its profile.")
        return self._run("headless", cwd=cwd, timeout=600, env=env, prompt=prompt, model=model, tools=tools,
                         options=fill(option or [], {"tools": tools}))

    def connectors(self) -> set[str]:
        """The connected MCP servers its turns can use, as tool-prefix names (`server_name`)."""
        pattern = re.compile(self.p.get("connectors", {}).get("connected", r"$^"), re.M)
        return {connector_key(m.group("name")) for m in pattern.finditer(self._run("connectors", timeout=60))}


    def plugins(self) -> set[str]:
        """The names of its enabled plugins ("hq" for the row "hq@hq")."""
        spec = self.p.get("plugins", {})
        rows = json.loads(self._run("plugins", timeout=60) or "[]")
        return {str(r.get(spec.get("id", "id")) or "").split("@")[0] for r in rows
                if r.get(spec.get("enabled", "enabled"), True)}


def _has_line(path: Path, start: int, fields: dict) -> bool:
    """A JSON line written to `path` after byte `start` with all these fields."""
    try:
        with path.open("rb") as f:
            f.seek(start)
            lines = f.read().splitlines()
    except OSError:
        return False
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and all(row.get(k) == v for k, v in fields.items()):
            return True
    return False


def _in_pty(argv: list[str], cwd: str | None, done, timeout: float) -> str | None:
    """Run a command that needs a terminal until `done()` says it did its work, then hang up on it.
    None on success; else what it printed (it exited first, or `timeout` passed)."""
    identity = {*session_envs().values(), "HQ_ADDRESS", "HQ_NO_RING"}   # whoever runs it, from any harness
    env = {k: v for k, v in os.environ.items()          # not a session of its own: no inherited identity
           if k not in identity and not (k.startswith("CLAUDE_CODE_") or k in ("CLAUDECODE", "CLAUDE_PID"))}
    master, slave = os.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
    try:
        proc = subprocess.Popen(argv, cwd=cwd, env={**env, "TERM": "xterm-256color"}, stdin=slave, stdout=slave,
                                stderr=slave, close_fds=True, start_new_session=True,
                                preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))
    except OSError as exc:
        os.close(master)
        os.close(slave)
        return str(exc)
    os.close(slave)
    os.set_blocking(master, False)
    screen, ok, until = bytearray(), False, time.monotonic() + timeout
    try:
        while time.monotonic() < until:
            try:
                screen += os.read(master, 65536)     # keep its output flowing: a full terminal would stall it
            except OSError:
                pass
            if done():
                ok = True
                break
            if proc.poll() is not None:
                ok = done()
                break
            time.sleep(0.1)
    finally:
        os.close(master)                             # the hang-up: it detaches; the session runs on
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGHUP)
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                proc.terminate()
    return None if ok else re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", screen.decode(errors="replace")).strip()


def _prompt_text(line: str) -> str:
    """The person's words in one transcript line (Claude Code's JSONL), skipping tool results, meta lines and
    slash-command echoes."""
    try:
        row = json.loads(line)
    except ValueError:
        return ""
    if row.get("type") != "user" or row.get("isMeta"):
        return ""
    content = (row.get("message") or {}).get("content")
    if isinstance(content, list):
        content = " ".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    text = " ".join(str(content or "").split())
    return "" if text.startswith("<") else text


def last_reply(path: Path, tail: int = 512 * 1024) -> tuple[str, str] | None:
    """The session's last words to the person in a transcript (Claude Code's JSONL): the newest assistant line
    with text, as (its uuid, the text). None when there is none in the file's tail."""
    try:
        with path.open("rb") as f:
            f.seek(max(0, path.stat().st_size - tail))
            lines = f.read().splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if b'"assistant"' not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        content = (row.get("message") or {}).get("content") if row.get("type") == "assistant" else None
        if not isinstance(content, list):
            continue
        text = "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text").strip()
        if text:
            return str(row.get("uuid") or ""), text
    return None


_PROMPTS: dict[str, str] = {}


def first_prompt(s: Session) -> str:
    """A session's first prompt, kept once found (it never changes)."""
    if s.session not in _PROMPTS:
        try:
            text = adapter(s.harness).first_prompt(s.session) if hasattr(adapter(s.harness), "first_prompt") else ""
        except HQError:
            text = ""
        if not text:
            return ""
        _PROMPTS[s.session] = text[:300]
    return _PROMPTS[s.session]


def connector_key(name: str) -> str:
    """A server's name as tool names carry it: "plugin:slack:slack" and "mcp__plugin_slack_slack__x"
    both give plugin_slack_slack."""
    if name.startswith("mcp__"):
        name = name[5:].split("__")[0]
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


STYLES = {"managed": Managed}
ADAPTERS: dict[str, Adapter] = {}      # adapters set in code; tests put fakes here


def profile_dirs() -> list[Path]:
    return [Path(__file__).parent / "harnesses", core.home() / "harnesses"]


def profiles() -> dict[str, dict]:
    out = {}
    for folder in profile_dirs():
        for path in sorted(folder.glob("*.toml")):
            try:
                profile = tomllib.loads(path.read_text())
            except tomllib.TOMLDecodeError as exc:
                raise HQError(f"{path} is not valid TOML: {exc}") from exc
            out[profile.get("name", path.stem)] = {"name": path.stem, **profile}
    return out


def names() -> list[str]:
    return sorted({*profiles(), *ADAPTERS})


def default() -> str:
    return config.get("harnesses.default")


def enabled() -> list[str]:
    return list(config.get("harnesses.enabled"))


def adapter(name: str | None = None) -> Adapter:
    name = name or default()
    if name in ADAPTERS:
        return ADAPTERS[name]
    profile = profiles().get(name)
    if profile is None:
        raise HQError(f"no harness {name!r}; known: {', '.join(names())}.")
    style = profile.get("style", "managed")
    if style not in STYLES:
        raise HQError(f"harness {name!r} is {style!r}, which hq cannot run yet (it runs: {', '.join(STYLES)}).")
    return STYLES[style](profile)


def session_envs() -> dict[str, str]:
    """harness -> the environment variable that carries its session id inside a session."""
    return {name: p["session_env"] for name, p in profiles().items() if p.get("session_env")}


def all_sessions() -> tuple[list[Session], dict[str, str]]:
    """Every live session from every enabled harness, plus {harness: error} for any that could not answer."""
    sessions, errors = [], {}
    for name in enabled():
        try:
            sessions.extend(adapter(name).sessions())
        except (HQError, ValueError) as exc:
            errors[name] = str(exc)
    return sessions, errors
