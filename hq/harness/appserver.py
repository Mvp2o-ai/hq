"""The app-server session host (style "app-server"): a CLI whose background sessions live in a local daemon that
speaks the app-server JSON-RPC protocol over a WebSocket on a unix socket (Codex's `codex app-server daemon`).
Threads are sessions, turns are what a session does: thread/start and turn/start launch one, turn/steer puts mail
into a running turn, turn/interrupt stops it, thread/resume brings back one the daemon has unloaded, and
thread/archive removes it.

The daemon remembers a thread's conversation but not the settings it was started with, so hq keeps them
(`<hq home>/harness-state/<harness>.json`: cwd, name, environment, permission settings) and sends them again on
every resume. That record is also how hq knows which threads are its own: the background sessions it lists.

The profile names the parts: [server] (socket, client name), [commands] serve (starts the daemon), [thread]
(settings for every thread, and where in its config the environment goes), [permission_modes] (hq's modes as
thread settings), [status] (the daemon's thread states as hq's process words).
"""
from __future__ import annotations

import copy
import fcntl
import json
import os
import subprocess
import time
from pathlib import Path

from .. import __version__, core
from ..core import HQError
from .base import Base, Session, fill
from .rpc import Client


def _get(tree: dict, path: list[str]):
    for key in path:
        tree = tree.get(key) if isinstance(tree, dict) else None
    return tree


def _set(tree: dict, path: list[str], value) -> None:
    for key in path[:-1]:
        tree = tree.setdefault(key, {})
    tree[path[-1]] = value


class AppServer(Base):
    def __init__(self, profile: dict):
        super().__init__(profile)
        self.server = profile.get("server", {})
        self.socket = os.path.expanduser(self.server.get("socket", ""))

    # ----- The daemon ---------------------------------------------------------------

    def client(self, start: bool = False) -> Client:
        """A connection to the daemon. `start`: start it first when it is not running (`commands.serve`), with no
        session's identity in its environment: every thread's shell inherits the daemon's. A socket left by a daemon
        that died counts as not running."""
        if os.path.exists(self.socket):
            try:
                return Client(self.socket, self.server.get("client", "hq"), __version__)
            except HQError:
                if not start:
                    raise
        if start:
            self._serve()
        if not os.path.exists(self.socket):
            raise HQError(f"{self.name}'s daemon is not running (no {self.socket}).")
        return Client(self.socket, self.server.get("client", "hq"), __version__)

    def _serve(self) -> None:
        """Start the daemon (`commands.serve`) and wait for its socket."""
        from . import child_env
        serve = self.p.get("commands", {}).get("serve")
        if not serve:
            raise HQError(f"{self.name}'s daemon is not running, and its profile has no commands.serve to start it.")
        # It serves every thread, so it carries no one's hq home either; a thread that needs one is given it.
        env = {k: v for k, v in child_env().items() if k != "HQ_HOME"}
        try:
            out = subprocess.run([*self.binary, *fill(serve, {})], capture_output=True, text=True, timeout=60,
                                 env=env, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as exc:
            raise HQError(f"{self.name} could not start its daemon: {exc}") from exc
        if out.returncode != 0:
            raise HQError(f"{self.name} could not start its daemon: {(out.stderr or out.stdout).strip()[-300:]}")
        until = time.monotonic() + 15
        while not os.path.exists(self.socket) and time.monotonic() < until:
            time.sleep(0.2)

    # ----- What hq keeps per thread ---------------------------------------------------

    def _state_path(self) -> Path:
        folder = core.home() / "harness-state"
        folder.mkdir(exist_ok=True)
        return folder / f"{self.name}.json"

    def _threads(self) -> dict[str, dict]:
        path = self._state_path()
        try:
            text = path.read_text()
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise HQError(f"cannot read {path}: {exc}") from exc
        try:
            return json.loads(text) if text.strip() else {}
        except ValueError as exc:
            raise HQError(f"{path} is not valid JSON ({exc}); hq will not guess which threads are its own.") from exc

    def _change(self, change) -> None:
        """Change the kept threads under a lock (launches and rings run in several processes at once), written
        whole or not at all."""
        path = self._state_path()
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            threads = self._threads()
            change(threads)
            tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(threads, indent=1))
            os.replace(tmp, path)

    def _keep(self, thread: str, **record) -> None:
        self._change(lambda threads: threads.__setitem__(thread, {**threads.get(thread, {}), **record}))

    def _forget(self, thread: str) -> None:
        self._change(lambda threads: threads.pop(thread, None))

    def permission_mode(self, session: str) -> str | None:
        return self._threads().get(session, {}).get("permission_mode")

    def _settings(self, c: Client, cwd: str, env: dict[str, str], permission_mode: str | None) -> dict:
        """thread/start's (and thread/resume's) settings: the profile's [thread] settings, the permission mode's,
        and the environment, which replaces any session identity the daemon itself carries. A thread's config
        replaces lists rather than adding to them, so the person's own settings at those places (read from the
        daemon) are kept and hq's added to them."""
        spec = self.p.get("thread", {})
        out = copy.deepcopy(spec.get("settings", {}))
        if permission_mode:
            mode = self.p.get("permission_modes", {}).get(permission_mode)
            if mode is None:
                raise HQError(f"{self.name} has no permission mode {permission_mode!r}; it has: "
                              f"{', '.join(self.p.get('permission_modes', {}))}.")
            out.update(copy.deepcopy(mode))
        config = out.setdefault("config", {})
        # the person's own config only: a repo's project layer is the repo's to set, through Codex's trust check
        from ..setup import MCP_NAME
        theirs = c.call("config/read", {}).get("config", {}) \
            if spec.get("env") or spec.get("env_exclude") or spec.get("mcp_servers") else {}
        server = (_get(theirs, spec["mcp_servers"]) or {}).get(MCP_NAME) if spec.get("mcp_servers") else None
        if isinstance(server, dict) and env:
            # hq's MCP server, when the person has connected it: started for this thread with its address, as
            # its shell is (the daemon gives MCP servers no thread identity of their own)
            _set(config, [*spec["mcp_servers"], MCP_NAME, "env"], {**(server.get("env") or {}), **env})
        if spec.get("env"):
            _set(config, spec["env"], {**(_get(theirs, spec["env"]) or {}), **env})
        if spec.get("env_exclude"):
            from . import identity_env
            own = {self.p.get("session_env"), *self.p.get("identity_env", [])}
            # hq's home too, unless given: a daemon started outside hq may carry someone's
            ours = [p for p in [*identity_env(), "HQ_HOME"] if p not in env and p not in own]
            _set(config, spec["env_exclude"], list(dict.fromkeys([*(_get(theirs, spec["env_exclude"]) or []), *ours])))
        out["cwd"] = cwd
        return out

    # ----- Sessions -------------------------------------------------------------------

    def _process(self, status: dict | None) -> str:
        """The daemon's thread status as hq's process word: busy, waiting, idle, or "" (nothing running it)."""
        words = self.p.get("status", {})
        status = status or {}
        for flag in status.get("activeFlags") or []:
            if flag in words:
                return words[flag]
        return words.get(status.get("type") or "", "")

    def sessions(self) -> list[Session]:
        """hq's threads (launched or resumed by hq), with what each is doing now. With the daemon down, none runs.
        One hq stopped is left out until it runs again, as a CLI leaves out a stopped background session: mail
        resumes it by id. One the daemon no longer has (archived or deleted outside hq) is left out too."""
        threads = self._threads()
        if not threads:
            return []
        rows: dict[str, dict] | None = None             # None: the daemon is down (or died), so nothing runs
        if os.path.exists(self.socket):
            try:
                c = self.client()
            except HQError:
                c = None
            if c is not None:
                with c:
                    rows, ids = {}, list(threads)
                    for i in range(0, len(ids), 100):
                        for row in c.call("thread/list", {"includedThreadIds": ids[i:i + 100],
                                                          "limit": 100, "sourceKinds": []}).get("data", []):
                            rows[row["id"]] = row
        found = []
        for tid, kept in threads.items():
            row = (rows or {}).get(tid, {})
            if not row and rows is not None:
                continue
            process = self._process(row.get("status"))
            if kept.get("stopped") and process not in ("busy", "waiting"):
                continue
            found.append(Session(
                harness=self.name, session=tid, handle=tid, cwd=row.get("cwd") or kept.get("cwd") or "",
                name=row.get("name") or kept.get("name") or "", kind="background",
                raw_state={"busy": "busy", "waiting": "waiting"}.get(process, "idle"),
                started=row.get("createdAt") or kept.get("started"), process=process))
        return found

    def _session(self, thread: str) -> Session | None:
        return next((s for s in self.sessions() if s.session == thread), None)

    def launch(self, cwd: str, name: str, env: dict[str, str], prompt: str,
               worktree: str | None = None, permission_mode: str | None = None,
               model: str | None = None) -> Session:
        """Start a thread and its first turn. `worktree`: hq makes the git worktree (the daemon makes none) and the
        thread runs there."""
        if worktree:
            if "worktree" not in self.can:
                raise HQError(f"{self.name} cannot take a worktree.")
            cwd = make_worktree(cwd, worktree)
        if permission_mode and "permission_mode" not in self.can:
            raise HQError(f"{self.name} cannot take a permission mode.")
        with self.client(start=True) as c:
            settings = self._settings(c, cwd, env, permission_mode)
            if model:
                settings["model"] = model
            response = c.call("thread/start", settings)
            thread = response["thread"]
            tid = thread["id"]
            try:
                if model and response.get("model") not in (None, model):
                    raise HQError(f"{self.name} did not select {model}.")
                self._keep(tid, cwd=cwd, name=name, env=env, permission_mode=permission_mode,
                           model=model, started=time.time())
                if name:
                    c.call("thread/name/set", {"threadId": tid, "name": name})
                c.call("turn/start", {"threadId": tid, "input": _text(prompt), **({"model": model} if model else {})})
            except (HQError, OSError):
                try:
                    self._forget(tid)           # a thread with no work is not hq's to list
                    c.call("thread/archive", {"threadId": tid})
                except (HQError, OSError):
                    pass
                raise
        return Session(self.name, tid, tid, cwd, name, "background", "busy", time.time(), "busy")

    def resume(self, session: str, prompt: str | None, cwd: str | None) -> str | None:
        """Load a thread the daemon has let go (or never had: one started in a terminal), with hq's settings for it,
        and start a turn when there is a prompt. A thread whose turn is running is refused: ring it instead."""
        kept = self._threads().get(session, {})
        live = self._session(session) if kept else None
        if live is not None and live.process in ("busy", "waiting"):
            raise HQError(f"{session[:8]} is running a turn; ring it instead of resuming it.")
        where = cwd or kept.get("cwd")
        with self.client(start=True) as c:
            settings = self._settings(c, where or "", kept.get("env") or {}, kept.get("permission_mode"))
            if not where:
                settings.pop("cwd")  # let the daemon recover the original folder
            if kept.get("model"):
                settings["model"] = kept["model"]
            response = c.call("thread/resume", {"threadId": session, "excludeTurns": True, **settings})
            if kept.get("model") and response.get("model") not in (None, kept["model"]):
                raise HQError(f"{self.name} did not resume with {kept['model']}.")
            thread = response["thread"]
            self._keep(session, cwd=thread.get("cwd") or where or "", name=kept.get("name") or thread.get("name") or "",
                       env=kept.get("env") or {}, permission_mode=kept.get("permission_mode"),
                       started=kept.get("started") or thread.get("createdAt"), stopped=False)
            if prompt:
                c.call("turn/start", self._turn(session, prompt))
        return session

    def attach(self, session: Session) -> list[str]:
        """The TUI on the daemon's live thread. One nothing runs is loaded first, with hq's settings for it: the TUI
        would load it with the person's own config, and it would then stay loaded without hq's."""
        argv = self.command("attach", handle=session.handle, session=session.session)
        if session.process == "":
            self.resume(session.session, None, session.cwd or None)
        return argv

    def _active_turn(self, c: Client, thread: str) -> str | None:
        turns = c.call("thread/turns/list", {"threadId": thread, "limit": 1}).get("data", [])
        return turns[0]["id"] if turns and turns[0].get("status") == "inProgress" else None

    def stop(self, session: Session) -> None:
        """Interrupt its running turn and leave it out of the list; it stays, to be resumed. With the daemon down
        (or a socket left by one that died), no turn runs to interrupt."""
        if os.path.exists(self.socket):
            try:
                c = self.client()
            except HQError:
                c = None
            if c is not None:
                with c:
                    turn = self._active_turn(c, session.session)
                    if turn:
                        c.call("turn/interrupt", {"threadId": session.session, "turnId": turn})
        if session.session in self._threads():
            self._keep(session.session, stopped=True)

    def remove(self, session: Session) -> None:
        """Stop it and archive the thread (its conversation is kept, out of the lists); hq forgets it."""
        self.stop(session)
        with self.client(start=True) as c:
            try:
                c.call("thread/archive", {"threadId": session.session})
            except HQError as exc:
                if "not found" not in str(exc):
                    raise
        self._forget(session.session)

    # ----- Mail -----------------------------------------------------------------------

    def delivers(self, session: Session) -> bool:
        """A running turn takes mail as it goes (turn/steer)."""
        return "deliver" in self.can and session.process == "busy"

    def restarts(self, session: Session) -> bool:
        return False                        # nothing here ever restarts a session to hand it mail

    def restart(self, session: Session, prompt: str) -> None:
        """The ring of last resort, after a delivery failed: nothing is restarted here, it is rung again."""
        if self.ring(session, prompt) is None:
            raise HQError(f"{session.session[:8]} is waiting on a person; not rung.")

    def _turn(self, session: str, prompt: str) -> dict:
        model = self._threads().get(session, {}).get("model")
        return {"threadId": session, "input": _text(prompt), **({"model": model} if model else {})}

    def ring(self, session: Session, prompt: str) -> str | None:
        """Hand a prompt to a thread: into its running turn ("queued"), a new turn when it sits idle in the daemon
        ("rang"), or a resume when the daemon has let it go ("resumed"). None while it waits on a person (an
        approval), which is theirs to answer."""
        if "ring" not in self.can:
            return None
        if self.delivers(session):
            self.deliver(session, prompt)
            return "queued"
        if session.process == "waiting":
            return None
        if session.process == "":
            self.resume(session.session, prompt, session.cwd or None)
            return "resumed"
        try:
            with self.client() as c:
                c.call("turn/start", self._turn(session.session, prompt))
        except HQError as exc:
            if "not found" not in str(exc):
                raise
            self.resume(session.session, prompt, session.cwd or None)    # unloaded since it was listed
            return "resumed"
        return "rang"

    def deliver(self, session: Session, text: str) -> None:
        with self.client() as c:
            turn = self._active_turn(c, session.session)
            if turn is None:                # the turn ended meanwhile: a new one takes it
                c.call("turn/start", self._turn(session.session, text))
                return
            c.call("turn/steer", {"threadId": session.session, "expectedTurnId": turn, "input": _text(text)})


def _text(text: str) -> list[dict]:
    return [{"type": "text", "text": text}]


def make_worktree(cwd: str, name: str) -> str:
    """A git worktree for a new session, where hq keeps its members' (<repo>/.claude/worktrees/<name>, on branch
    worktree-<name>), for a harness that makes none itself. Returns its folder; an existing one is reused."""
    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=60)
    top = git("rev-parse", "--path-format=absolute", "--git-common-dir")
    if top.returncode != 0:
        raise HQError(f"{cwd} is not a git repository; a worktree needs one.")
    common = Path(top.stdout.strip())
    root = common.parent if common.name == ".git" else common
    tree = root / ".claude" / "worktrees" / name
    if tree.is_dir():
        return str(tree)
    made = git("worktree", "add", "-b", f"worktree-{name}", str(tree), "HEAD")
    if made.returncode != 0:
        made = git("worktree", "add", str(tree), f"worktree-{name}")      # the branch is left from before
    if made.returncode != 0:
        raise HQError(f"could not make the worktree {tree}: {made.stderr.strip()[-300:]}")
    return str(tree)
