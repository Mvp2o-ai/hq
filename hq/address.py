"""Who an agent is: its address, `project/task`.

The project is the main repo's folder name, so every worktree of `web` is project `web`.
The task comes from, in order:
  1. a binding stored against the agent's session id (Claude Code's CLAUDE_CODE_SESSION_ID): hq writes it
     at launch and when it seats a session, so a seat can move to another session;
  2. HQ_ADDRESS in the environment (set when hq launches the agent; the cockpit's is the person's handle,
     and that one always wins);
  3. a binding stored against its worktree path (harnesses without a session id: Cursor, Codex).
With none of these the agent is unbound and its address is the bare project.
"""
from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import config, core, harness
from .core import HQError

HUMAN = os.environ.get("HQ_HUMAN") or config.get("human.handle") or getpass.getuser().lower()
NAME = config.get("human.name") or HUMAN.capitalize()      # what prompts and the page call the person
HQ = "hq"                                                  # hq itself, as a sender (it fires reviews)
BROADCAST = "all"


_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


@dataclass(frozen=True)
class Identity:
    address: str
    project: str
    task: str | None
    source: str            # env, session, worktree, unbound
    session: str | None
    harness: str | None
    cwd: str

    @property
    def bound(self) -> bool:
        return self.task is not None


def split(address: str) -> tuple[str, str | None]:
    project, _, task = address.partition("/")
    return project, (task or None)


def validate(address: str) -> str:
    """Accept project, project/task, @orch, all, or the human (their handle, or `human`, which skills say
    so they work for anyone)."""
    if address == "human":
        return HUMAN
    if address in (BROADCAST, HUMAN):
        return address
    if address.startswith("@"):
        if not _SEGMENT.match(address[1:]):
            raise HQError(f"not a valid orchestration address: {address!r}")
        return address
    project, task = split(address)
    if not _SEGMENT.match(project) or (task is not None and not _SEGMENT.match(task)):
        raise HQError(f"not a valid address: {address!r}. Use project or project/task.")
    return address


def slug(text: str, limit: int = 28) -> str:
    words = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (words[:limit].rstrip("-") or "task")


def _git(args: list[str], cwd: str) -> str | None:
    try:
        out = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 and out.stdout.strip() else None


def project_name(cwd: str | None = None) -> str:
    """HQ_PROJECT, else the main repo's folder name, else the folder's name."""
    override = os.environ.get("HQ_PROJECT", "").strip()
    if override:
        return override
    cwd = cwd or os.getcwd()
    common = _git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd)
    if common:
        git_dir = Path(common)
        root = git_dir.parent if git_dir.name == ".git" else git_dir
        if root.name:
            return root.name.removesuffix(".git")
    return Path(cwd).name


def in_git(cwd: str) -> bool:
    return _git(["rev-parse", "--git-dir"], cwd) is not None


def worktree_root(cwd: str | None = None) -> str:
    cwd = cwd or os.getcwd()
    return _git(["rev-parse", "--show-toplevel"], cwd) or os.path.realpath(cwd)


def current_session() -> tuple[str | None, str | None]:
    """The harness and session id this process runs in: each harness profile's `session_env`, then
    HQ_SESSION_ID (a session hq names itself)."""
    for harness_name, var in [*harness.session_envs().items(), ("hq", "HQ_SESSION_ID")]:
        value = os.environ.get(var, "").strip()
        if value:
            return harness_name, value
    return None, None


# ----- Bindings ---------------------------------------------------------------

def _bindings_dir() -> Path:
    path = core.home() / "bindings"
    path.mkdir(exist_ok=True)
    return path


def _session_file(session: str) -> Path:
    return _bindings_dir() / f"session-{session}.json"


def _worktree_file(root: str) -> Path:
    return _bindings_dir() / f"worktree-{hashlib.sha1(root.encode()).hexdigest()[:16]}.json"


def _read_binding(path: Path) -> str | None:
    try:
        return json.loads(path.read_text())["address"]
    except (OSError, ValueError, KeyError):
        return None


def whoami(cwd: str | None = None) -> Identity:
    cwd = cwd or os.getcwd()
    harness, session = current_session()
    env_address = os.environ.get("HQ_ADDRESS", "").strip()
    if session and env_address != HUMAN:
        bound = _read_binding(_session_file(session))
        if bound:
            project, task = split(bound)
            return Identity(bound, project, task, "session", session, harness, cwd)
    if env_address:
        validate(env_address)
        project, task = split(env_address)
        return Identity(env_address, project, task, "env", session, harness, cwd)
    bound = _read_binding(_worktree_file(worktree_root(cwd)))
    if bound:
        project, task = split(bound)
        return Identity(bound, project, task, "worktree", session, harness, cwd)
    project = project_name(cwd)
    return Identity(project, project, None, "unbound", session, harness, cwd)


def bound_session(session: str) -> str | None:
    """The address a session is bound to, if any."""
    return _read_binding(_session_file(session))


def bind_session(session: str, address: str) -> None:
    _session_file(session).write_text(json.dumps({"address": address}))


def unbind_session(session: str, address: str) -> None:
    """Take the address back from a session, if it still holds that one."""
    if _read_binding(_session_file(session)) == address:
        _session_file(session).unlink(missing_ok=True)


def bind(task: str, cwd: str | None = None, log: bool = True) -> Identity:
    """Bind the calling agent to project/task, by session id when it has one, else by worktree."""
    if not _SEGMENT.match(task):
        raise HQError(f"not a valid task: {task!r}. Use letters, digits, dot, dash or underscore.")
    me = whoami(cwd)
    if me.source == "env":
        raise HQError(f"your address is fixed by HQ_ADDRESS ({me.address}); it cannot be rebound.")
    address = f"{me.project}/{task}"
    if me.session:
        bind_session(me.session, address)
        source = "session"
    else:
        _worktree_file(worktree_root(me.cwd)).write_text(json.dumps({"address": address}))
        source = "worktree"
    if log:
        core.append({"kind": "bind", "from": address, "session": me.session,
                     "harness": me.harness, "cwd": me.cwd})
    return Identity(address, me.project, task, source, me.session, me.harness, me.cwd)


def unbind(cwd: str | None = None) -> Identity:
    me = whoami(cwd)
    if me.source == "env":
        raise HQError(f"your address is fixed by HQ_ADDRESS ({me.address}); it cannot be unbound.")
    if me.source == "session" and me.session:
        _session_file(me.session).unlink(missing_ok=True)
    elif me.source == "worktree":
        _worktree_file(worktree_root(me.cwd)).unlink(missing_ok=True)
    return whoami(cwd)
