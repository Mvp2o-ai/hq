"""The managed session host (style "managed"): a CLI that runs and lists its own background sessions, driven
entirely by its profile's argument templates (Claude Code's `--bg`, `agents --json`, `stop`, `rm`)."""
from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import struct
import subprocess
import termios
import time
from pathlib import Path

from ..core import HQError
from .base import Base, Session, fill, first


def _state(row: dict, rules: list[str]) -> str:
    """The first rule that matches: "field=value" when the row has that value, else "field" when set."""
    for rule in rules:
        field, _, value = rule.partition("=")
        if value and row.get(field) == value:
            return value
        if not value and row.get(field):
            return str(row[field])
    return ""


class Managed(Base):
    """Any CLI that runs and lists its own background sessions, driven by its profile."""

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
                harness=self.name, session=sid, handle=str(first(r, spec.get("handle")) or sid[:8]),
                cwd=r.get(spec.get("cwd", "cwd")) or "", name=r.get(spec.get("name", "name")) or "",
                kind=r.get(spec.get("kind", "kind")) or "", raw_state=_state(r, spec.get("state", [])),
                started=started / spec.get("started_per_second", 1) if started else None,
                process=str(r.get(spec["process"]) or "") if spec.get("process") else None))
        return found

    def launch(self, cwd: str, name: str, env: dict[str, str], prompt: str,
               worktree: str | None = None, permission_mode: str | None = None,
               model: str | None = None) -> Session:
        """Start a background session. `worktree` names the git worktree the CLI makes for it; the
        returned session's cwd is that worktree."""
        options = self.model_options(model)
        if permission_mode:
            permission_mode = self.p.get("permission_aliases", {}).get(permission_mode, permission_mode)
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
        from ..models import stored
        model = stored(self.name, session)
        out = self._run("resume", cwd=cwd, session=session, prompt=prompt or "", options=self.model_options(model))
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
    from . import child_env
    env = child_env()                                   # not a session of its own: no inherited identity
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
