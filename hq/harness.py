"""Harness adapters: how hq lists, launches, resumes and stops an agent's session.

Each adapter answers the same questions for its harness. Claude Code is the first; Codex and Cursor
plug in by registering another adapter. Nothing outside this module runs a harness's CLI.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import asdict, dataclass
from typing import Protocol

from .core import HQError

# Harness words mapped to the cockpit's states (design/cockpit.html: working, blocked, idle, ...).
# Claude's background "done" means its turn finished, not that the agent stood down.
STATE_WORDS = {"busy": "working", "working": "working", "running": "working",
               "blocked": "blocked", "waiting": "blocked", "idle": "idle", "done": "idle"}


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

    @property
    def state(self) -> str:
        return STATE_WORDS.get(self.raw_state, self.raw_state or "idle")

    def to_json(self) -> dict:
        return {**asdict(self), "state": self.state}


class Adapter(Protocol):
    name: str

    def sessions(self) -> list[Session]: ...
    def launch(self, cwd: str, name: str, env: dict[str, str], prompt: str,
               worktree: str | None = None, permission_mode: str | None = None) -> Session: ...
    def resume(self, session: str, prompt: str | None, cwd: str | None) -> None: ...
    def stop(self, session: Session) -> None: ...
    def remove(self, session: Session) -> None: ...
    def ring(self, session: Session, prompt: str) -> bool: ...
    def run_turn(self, prompt: str, cwd: str, model: str, tools: list[str], env: dict[str, str]) -> str: ...


_BACKGROUNDED = re.compile(r"backgrounded · ([0-9a-f]{6,})")


def _activity(row: dict) -> str:
    """Claude rows: `status` is what the process is doing now (busy, idle, waiting); a background
    row's `state` is its task's outcome (working, blocked, done) and can say working while the
    process sits idle. A busy process is working; otherwise blocked wins; then the live status;
    else the state."""
    if row.get("status") == "busy":
        return "busy"
    if row.get("state") == "blocked":
        return "blocked"
    return row.get("status") or row.get("state") or ""


class Claude:
    name = "claude"

    def _run(self, args: list[str], cwd: str | None = None, timeout: float = 30) -> str:
        try:
            out = subprocess.run(["claude", *args], cwd=cwd, capture_output=True, text=True,
                                 timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            raise HQError(f"claude {args[0]} failed: {exc}") from exc
        if out.returncode != 0:
            raise HQError(f"claude {' '.join(args[:2])} exited {out.returncode}: "
                          f"{(out.stderr or out.stdout).strip()[:400]}")
        return out.stdout

    def sessions(self) -> list[Session]:
        rows = json.loads(self._run(["agents", "--json"]) or "[]")
        found = []
        for r in rows:
            if not r.get("sessionId"):
                continue
            found.append(Session(
                harness=self.name, session=r["sessionId"],
                handle=str(r.get("id") or r.get("pid") or r["sessionId"][:8]),
                cwd=r.get("cwd", ""), name=r.get("name", ""), kind=r.get("kind", ""),
                raw_state=_activity(r),
                started=(r["startedAt"] / 1000) if r.get("startedAt") else None))
        return found

    def launch(self, cwd: str, name: str, env: dict[str, str], prompt: str,
               worktree: str | None = None, permission_mode: str | None = None) -> Session:
        """Start a background session. `worktree` names the git worktree Claude Code makes for it
        (-w); the returned session's cwd is that worktree.

        --bg needs a folder Claude Code already trusts; its error says so. The env in --settings
        reaches the session's shell and is kept when the session is resumed.
        """
        args = ["--bg", "-n", name, "--settings", json.dumps({"env": env})]
        if worktree:
            args += ["-w", worktree]
        if permission_mode:
            args += ["--permission-mode", permission_mode]
        out = self._run([*args, prompt], cwd=cwd)
        match = _BACKGROUNDED.search(out)
        if match:
            for s in self.sessions():
                if s.handle == match.group(1):
                    return s
        raise HQError(f"launched, but could not find the new session in `claude agents`: {out.strip()[:300]}")

    def resume(self, session: str, prompt: str | None, cwd: str | None) -> None:
        """Continue a stopped session in the background, with a new prompt or none."""
        self._run(["--bg", "--resume", session, *([prompt] if prompt else [])], cwd=cwd)

    def stop(self, session: Session) -> None:
        self._run(["stop", session.handle])

    def remove(self, session: Session) -> None:
        """Delete a stopped background session, and its worktree when that is safe (Claude Code decides)."""
        self._run(["rm", session.handle])

    def ring(self, session: Session, prompt: str) -> bool:
        """Hand a prompt to a live session that is between turns.

        Claude Code has no command that types into a running session, but a background session
        stopped and resumed keeps its conversation and saved options, so that is the ring. A
        session at work is left alone (it reads its mail at its next `hq wait`), and so is an
        interactive one, where a person is at the keyboard.
        """
        if session.kind != "background" or session.state != "idle":
            return False
        self.stop(session)
        self.resume(session.session, prompt, session.cwd or None)
        return True


    def run_turn(self, prompt: str, cwd: str, model: str, tools: list[str], env: dict[str, str]) -> str:
        """One headless turn (a listener): only the named tools, nothing saved as a session to resume."""
        args = ["-p", prompt, "--model", model, "--allowedTools", *tools, "--no-session-persistence"]
        try:
            out = subprocess.run(["claude", *args], cwd=cwd, capture_output=True, text=True, timeout=600,
                                 env={**os.environ, **env})
        except (OSError, subprocess.SubprocessError) as exc:
            raise HQError(f"claude -p failed: {exc}") from exc
        if out.returncode != 0:
            raise HQError(f"claude -p exited {out.returncode}: {(out.stderr or out.stdout).strip()[:400]}")
        return out.stdout


ADAPTERS: dict[str, Adapter] = {"claude": Claude()}


def adapter(name: str | None) -> Adapter:
    if name not in ADAPTERS:
        raise HQError(f"no harness adapter {name!r}; known: {', '.join(ADAPTERS)}.")
    return ADAPTERS[name]


def all_sessions() -> tuple[list[Session], dict[str, str]]:
    """Every live session from every harness, plus {harness: error} for any that could not answer."""
    sessions, errors = [], {}
    for name, a in ADAPTERS.items():
        try:
            sessions.extend(a.sessions())
        except (HQError, ValueError) as exc:
            errors[name] = str(exc)
    return sessions, errors
