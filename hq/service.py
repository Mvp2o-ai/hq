"""hq's background jobs: `hq service start | stop | restart | status [job]`.

A job is run by the OS, not by whichever terminal or agent started it, so it survives that terminal.
Parts declare their jobs (a `JOBS` list; hq/parts.py finds them). Two kinds:
- keep alive: restarted whenever it dies, until it is stopped on purpose;
- every N minutes: run once per interval.

A job either comes back at login (its file sits where the OS loads jobs at login, and is written down
in ~/.hq/installed.json) or lasts until it is stopped or the person logs out (its file stays in
~/.hq/services). Today's jobs:

  desk     the CLI Cockpit's server (hq/desk). Keep alive; started by `hq desk`, never at login.
  listen   intake (hq/intake.py): `hq listen --once` every `intake.every`; on across logins until stopped.
  housekeep  hq/housekeep.py: `hq housekeep` every `housekeep.every`; on across logins until stopped.

Logs: ~/.hq/logs/<job>.log. The backend is launchd on a Mac (hq/launchd.py).
"""
from __future__ import annotations

import hashlib
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import config, core, launchd
from .core import HQError, parse_duration

# What a job inherits from the shell that starts it. Never an agent's identity (HQ_ADDRESS,
# HQ_PROJECT, CLAUDE_CODE_*): a job speaks for nobody until it says so itself.
PASS_ENV = ("PATH", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "HQ_HOME", "HQ_HUMAN", "HQ_DEV_DIR", "HQ_ZSHRC",
            "HQ_INTAKE_DEFAULT")

backend = launchd               # tests replace it


@dataclass(frozen=True)
class Job:
    name: str
    help: str
    args: Callable[[dict], list[str]]     # hq's arguments, given start's options ({"port": …})
    keep_alive: bool = False
    every: str | None = None              # the config key that holds the interval
    at_login: bool = False
    check: Callable[[dict | None], None] | None = None   # before a start: the loaded job's info; may refuse


def jobs() -> dict[str, Job]:
    from . import parts                   # parts import this module for Job
    return {j.name: j for j in parts.jobs()}


def label(name: str) -> str:
    """hq.<job> for the account's own ~/.hq; another home (HQ_HOME, a second install) gets its own
    labels, so it never sees or stops this account's jobs."""
    try:
        import pwd                        # the account's home, whatever HOME says
        own = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".hq"
    except ImportError:
        own = Path.home() / ".hq"
    home = core.home().resolve()
    return f"hq.{name}" if home == own.resolve() else f"hq.{name}.{hashlib.sha1(str(home).encode()).hexdigest()[:8]}"


def spec(name: str, **options) -> dict:
    known = jobs()
    if name not in known:
        raise HQError(f"no job {name!r}; jobs: {', '.join(known)}.")
    job = known[name]
    env = {k: os.environ[k] for k in PASS_ENV if os.environ.get(k)}
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    folder = backend.login_dir() if job.at_login else core.home() / "services"
    return {"name": name, "label": label(name), "env": env, "log": core.home() / "logs" / f"{name}.log",
            "argv": [sys.executable, "-m", "hq", *job.args(options)], "keep_alive": job.keep_alive,
            "every": parse_duration(str(config.get(job.every))) if job.every else None,
            "at_login": job.at_login, "path": folder / f"{label(name)}.plist"}


def start(name: str, **options) -> dict:
    """Write the job's file and load it (which starts it)."""
    job = spec(name, **options)
    check = jobs()[name].check
    if check:
        check(backend.info(job["label"]))
    job["log"].parent.mkdir(parents=True, exist_ok=True)
    backend.load(job)
    if job["at_login"]:
        core.record_installed(job["path"], f"hq service start {name}")
    return job


def stop(name: str) -> None:
    job = spec(name)
    backend.unload(job["label"])
    Path(job["path"]).unlink(missing_ok=True)
    core.record_installed(job["path"], None)


def restart(name: str) -> None:
    """Restart a loaded job in place; start one that is not loaded."""
    job = spec(name)
    if backend.info(job["label"]) is None:
        start(name)
    else:
        backend.restart(job["label"])


def status(names: list[str] | None = None) -> list[dict]:
    out = []
    for name in names or list(jobs()):
        job = spec(name)
        info = backend.info(job["label"])
        out.append({"job": name, "on": info is not None, "running": bool(info and info["running"]),
                    "pid": info and info["pid"], "last_exit": info and info["last_exit"],
                    "every": job["every"], "at_login": job["at_login"], "log": str(job["log"])})
    return out
