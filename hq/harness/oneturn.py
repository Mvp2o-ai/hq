"""A session host for CLIs that create a chat, then run one stream-json turn per invocation.

Each conversation has a private record and transcript in harness-state. A short lock serializes changes
to the record. A separate lock, handed to a detached worker, stays held while it drains the queue.
The worker is the only process that ever signals its child. No pid from disk is trusted.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from .. import core
from ..core import HQError
from .appserver import make_worktree
from .base import Base, Session, fill


@contextlib.contextmanager
def locked(path: Path):
    try:
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield
    except OSError as exc:
        raise HQError(f"cannot run session {path.stem}: {exc}") from exc


def busy(path: Path) -> bool:
    with path.with_suffix(".running").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def read(path: Path) -> dict:
    try:
        record = json.loads(path.read_text())
    except FileNotFoundError:
        raise HQError(f"no hq conversation {path.stem}.") from None
    except (ValueError, OSError) as exc:
        raise HQError(f"cannot read {path}: {exc}") from exc
    if not isinstance(record, dict) or not {"cwd", "started", "name", "env", "permission_mode"} <= record.keys():
        raise HQError(f"invalid conversation record {path}.")
    return record


def save(path: Path, record: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record))
    os.replace(tmp, path)


class OneTurn(Base):
    def _folder(self) -> Path:
        folder = core.home() / "harness-state" / self.name
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        return folder

    def _path(self, sid: str) -> Path:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", sid):
            raise HQError(f"invalid {self.name} conversation id.")
        return self._folder() / f"{sid}.json"

    def transcript(self, session: str) -> Path | None:
        try:
            path = self._path(session).with_suffix(".jsonl")
        except HQError:
            return None                     # discovery also probes other providers' session ids
        return path if path.is_file() else None

    def permission_mode(self, session: str) -> str | None:
        return read(self._path(session))["permission_mode"]

    def last_reply(self, session: str) -> tuple[str, str] | None:
        # A blocked worker needs attention. It did not ask the question that the sweep looks for.
        try:
            if read(self._path(session)).get("error"):
                return None
        except HQError:
            return None
        return super().last_reply(session)

    def _session(self, path: Path, record: dict) -> Session:
        process = "busy" if busy(path) else ""
        error = record.get("error")
        name = record["name"] + (f" · {error}" if error else "")
        return Session(self.name, path.stem, path.stem, record["cwd"], name, "background",
                       process or ("blocked" if error else "idle"), record["started"], process)

    def sessions(self) -> list[Session]:
        found = []
        for path in self._folder().glob("*.json"):
            try:
                record = read(path)
            except HQError:
                if path.exists():                     # one bad record must not hide every other chat
                    found.append(Session(self.name, path.stem, path.stem, "", "unreadable record", "background",
                                         "blocked", None, ""))
                continue
            if not record.get("stopped"):
                found.append(self._session(path, record))
        return found

    def _options(self, mode: str | None) -> list[str]:
        if not mode:
            return []
        modes = self.p.get("permission_modes", {})
        if "permission_mode" not in self.can or mode not in modes:
            raise HQError(f"{self.name} has no permission mode {mode!r}; it has: {', '.join(modes)}.")
        return modes[mode]

    def launch(self, cwd: str, name: str, env: dict[str, str], prompt: str,
               worktree: str | None = None, permission_mode: str | None = None, model: str | None = None) -> Session:
        record = dict(name=name, env=env, permission_mode=permission_mode, model=model, started=time.time(),
                      pinned=self._pin())
        self._turn_options(record)
        if worktree:
            if "worktree" not in self.can:
                raise HQError(f"{self.name} cannot take a worktree.")
            cwd = make_worktree(cwd, worktree)
        record["cwd"] = cwd = os.path.realpath(cwd)
        path = self._path(str(uuid.uuid4()))
        with locked(path):
            if path.exists() or path.with_suffix(".jsonl").exists():
                raise HQError(f"{self.name} returned an existing chat id.")
            try:
                self._start(path, record, prompt, fresh=True)
            except (HQError, OSError):
                for suffix in (".jsonl", ".running", ".lock"):      # a chat never published leaves nothing
                    path.with_suffix(suffix).unlink(missing_ok=True)
                raise
            return self._session(path, record)

    def _turn_options(self, record: dict) -> list[str]:
        """Every turn's options: the chat's permission mode, then its model (kept for the whole chat)."""
        options = self._options(record["permission_mode"])
        if record.get("model"):
            template = self.p.get("options", {}).get("model")
            if template is None:
                raise HQError(f"{self.name} cannot choose a model.")
            options = [*options, *fill(template, {"model": record["model"]})]
        return options

    def _pin(self) -> dict[str, str | None]:
        """What decides the binary and the account, as it is now: the profile's [env] pin and key files' paths.
        A pinned name the launcher has not set takes the profile's [env] defaults value, if it has one."""
        spec = self.p.get("env", {})
        for key, file_var in spec.get("key_files", {}).items():
            if os.environ.get(key) and not os.environ.get(file_var):
                raise HQError(f"{key} is set; hq does not keep keys. Put it in a file (mode 600) and launch "
                              f"with {file_var}=<its path>.")
        names = [*spec.get("pin", []), *spec.get("key_files", {}).values()]
        defaults = {name: os.path.expanduser(value) for name, value in spec.get("defaults", {}).items() if name in names}
        return {name: os.environ.get(name) or defaults.get(name) for name in names}

    def _pinned(self, record: dict) -> dict[str, str]:
        """hq's environment without any session's identity or key, with the launch's pinned values in place of
        whoever is asking. A record from before pinning has none, and takes the asker's."""
        from . import child_env
        spec = self.p.get("env", {})
        env = child_env()
        for key in spec.get("key_files", {}):
            env.pop(key, None)
        for name, value in record.get("pinned", {}).items():
            env.pop(name, None)
            if value is not None:
                env[name] = value
        return env

    def _env(self, record: dict, sid: str) -> dict[str, str]:
        """A turn's environment: the pinned one, keys read from their files, then the session's own."""
        return self.with_keys({**self._pinned(record), **record["env"], self.p["session_env"]: sid})

    def with_keys(self, env: dict[str, str]) -> dict[str, str]:
        """`env` with each key read from its file now (the worker reads them again before every turn)."""
        for key, file_var in self.p.get("env", {}).get("key_files", {}).items():
            if env.get(file_var):
                try:
                    env = {**env, key: Path(env[file_var]).expanduser().read_text().strip()}
                except OSError as exc:
                    raise HQError(f"cannot read {file_var} ({env[file_var]}): {exc.strerror}") from exc
        return env

    def verify_history(self, cwd: str, sid: str, env: dict[str, str] | None = None) -> None:
        """`env`: the chat's pinned environment, which says where its CLI keeps history (default: this process's)."""
        if self.p.get("history") == "cursor-sqlite":
            from . import cursor_store
            cursor_store.verify(cwd, sid, os.environ if env is None else env)

    def _record(self, path: Path, cwd: str | None) -> dict:
        record = read(path)
        where = record["cwd"]
        if not isinstance(where, str) or not os.path.isdir(where) or os.path.realpath(where) != where:
            raise HQError(f"the original workspace for {path.stem} is missing or has moved.")
        if cwd and os.path.realpath(cwd) != where:
            raise HQError(f"{self.name} keeps this chat in {where}; resume it there.")
        self._turn_options(record)
        return record

    def verify_resume(self, session: str, cwd: str | None) -> None:
        """Preflight a stopped destination before moving a seat. Leave the chat stopped."""
        path = self._path(session)
        with locked(path):
            record = self._record(path, cwd)
            if busy(path):
                raise HQError(f"{session[:8]} is running a turn.")
            self.verify_history(record["cwd"], session, self._pinned(record))

    def _start(self, path: Path, record: dict, prompt: str, fresh: bool = False) -> None:
        """Under the record lock. Publish only after model activity in this exact chat."""
        options = self._turn_options(record)
        try:
            env = self._env(record, path.stem)
        except HQError as exc:
            self._failed(path, record, fresh, str(exc))
            raise
        with path.with_suffix(".running").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            proc = subprocess.Popen([sys.executable, "-m", "hq.harness.turn_worker", str(lock.fileno())],
                                    cwd=Path(__file__).resolve().parents[2], env=env, start_new_session=True,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    pass_fds=(lock.fileno(),), text=True)
            threading.Thread(target=proc.wait, daemon=True).start()
            with proc.stdin, proc.stdout:
                json.dump([self.p, str(path.resolve()), record["cwd"], prompt, options, fresh], proc.stdin)
                proc.stdin.close()
                result = proc.stdout.readline().strip()
                if result != "ready":
                    reason = result.removeprefix("start failed:").strip() or "turn worker failed to start"
                    self._failed(path, record, fresh, reason)
                    raise HQError(f"{self.name}: {reason}")
            record.update(stopped=False, error=None)
            save(path, record)

    def _failed(self, path: Path, record: dict, fresh: bool, reason: str) -> None:
        """A chat that was running and could not start its next turn shows why on its card. A new one is not
        published at all: its launcher gets the error."""
        if not fresh:
            record["error"] = " ".join(reason.split())[:400]
            save(path, record)

    def _resume(self, sid: str, prompt: str | None, cwd: str | None, queue: bool) -> str:
        path = self._path(sid)
        with locked(path):
            record = self._record(path, cwd)
            if busy(path):
                if not queue or record.get("stopped"):
                    raise HQError(f"{sid[:8]} is running a turn; ring it instead of resuming it.")
                record.setdefault("queue", []).append(prompt)
                save(path, record)
                return "queued"
            if prompt:
                self._start(path, record, prompt)
            else:
                self.verify_history(record["cwd"], sid, self._pinned(record))
                record["stopped"] = False              # ready for mail, no CLI call until there is a prompt
                save(path, record)
            return "resumed"

    def resume(self, session: str, prompt: str | None, cwd: str | None) -> str:
        self._resume(session, prompt, cwd, queue=False)
        return session

    def delivers(self, session: Session) -> bool:
        return "deliver" in self.can and session.process == "busy"

    def restarts(self, session: Session) -> bool:
        return False

    def restart(self, session: Session, prompt: str) -> None:
        self._resume(session.session, prompt, None, queue=False)

    def ring(self, session: Session, prompt: str) -> str | None:
        if "ring" not in self.can:
            return None
        return self._resume(session.session, prompt, None, queue="deliver" in self.can)

    def stop(self, session: Session) -> None:
        """The worker interrupts its own process group and drops its lock after the turn exits."""
        path = self._path(session.session)
        with locked(path):
            record = read(path)
            record.update(stopped=True, queue=[])
            save(path, record)
        until = time.monotonic() + 10
        while busy(path):
            if time.monotonic() >= until:
                raise HQError(f"{self.name} did not stop {path.stem[:8]} within 10s.")
            time.sleep(0.05)

    def remove(self, session: Session) -> None:
        """Forget hq's record. Keep its transcript for handoffs and leave the CLI's history alone."""
        self.stop(session)
        path = self._path(session.session)
        with locked(path):
            if not read(path).get("stopped") or busy(path):
                raise HQError(f"{path.stem[:8]} was resumed; not removed.")
            path.unlink()
            path.with_suffix(".running").unlink(missing_ok=True)
        path.with_suffix(".lock").unlink(missing_ok=True)
