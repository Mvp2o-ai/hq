"""hq's background jobs: `hq service start | stop | restart | status [job]`.

A job is run by the OS, not by whichever terminal or agent started it, so it survives that terminal.
Two kinds:
- keep alive: restarted whenever it dies, until it is stopped on purpose;
- every N minutes: run once per interval.

  desk     the CLI Cockpit's server. Keep alive. Starts only when asked (`hq desk` starts it), never
           at login; after `hq service stop desk` it stays down. Its job file stays in ~/.hq/services.
  listen   intake: `hq listen --once` every `intake.every` (15m). Off until started; then on, across
           logins, until stopped. Its job file sits where the OS loads jobs at login, so it is
           written down in ~/.hq/installed.json.

Logs: ~/.hq/logs/<job>.log. The backend is launchd on a Mac (hq/launchd.py).
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from . import config, core, launchd
from .core import HQError, parse_duration

JOBS = {
    "desk": "the CLI Cockpit's server; kept alive, started by `hq desk`, never at login",
    "listen": "intake: `hq listen --once` every intake.every; on across logins until stopped",
}
# What a job inherits from the shell that starts it. Never an agent's identity (HQ_ADDRESS,
# HQ_PROJECT, CLAUDE_CODE_*): a job speaks for nobody until it says so itself.
PASS_ENV = ("PATH", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "HQ_HOME", "HQ_HUMAN", "HQ_DEV_DIR", "HQ_ZSHRC",
            "HQ_INTAKE_DEFAULT")
INSTALLED = "installed.json"

backend = launchd               # tests replace it


def label(name: str) -> str:
    return f"hq.{name}"


def spec(name: str, port: int | None = None) -> dict:
    if name not in JOBS:
        raise HQError(f"no job {name!r}; jobs: {', '.join(JOBS)}.")
    env = {k: os.environ[k] for k in PASS_ENV if os.environ.get(k)}
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    job = {"name": name, "label": label(name), "env": env, "log": core.home() / "logs" / f"{name}.log"}
    hq = [sys.executable, "-m", "hq"]
    if name == "desk":
        return {**job, "argv": [*hq, "desk", "--serve", "--port", str(port or config.get("desk.port"))],
                "keep_alive": True, "every": None, "at_login": False,
                "path": core.home() / "services" / f"{label(name)}.plist"}
    return {**job, "argv": [*hq, "listen", "--once"], "keep_alive": False,
            "every": parse_duration(str(config.get("intake.every"))), "at_login": True,
            "path": backend.login_dir() / f"{label(name)}.plist"}


def _installed() -> dict:
    try:
        return json.loads((core.home() / INSTALLED).read_text())
    except (OSError, ValueError):
        return {"files": {}}


def _record(path: Path, by: str | None) -> None:
    data = _installed()
    if by:
        data["files"][str(path)] = by
    else:
        data["files"].pop(str(path), None)
    (core.home() / INSTALLED).write_text(json.dumps(data, indent=1) + "\n")


def _foreign_desk(job_pid: int | None) -> int | None:
    """The pid of a cockpit this job does not run (started by hand), if one is up."""
    try:
        pid = json.loads((core.home() / "desk.json").read_text())["pid"]
        os.kill(pid, 0)
    except (OSError, ValueError, KeyError):
        return None
    return None if pid == job_pid else pid


def start(name: str, port: int | None = None) -> dict:
    job = spec(name, port)
    if name == "desk":
        pid = _foreign_desk((backend.info(job["label"]) or {}).get("pid"))
        if pid:
            raise HQError(f"a cockpit started by hand is running (pid {pid}). Stop it (Ctrl+C in its terminal, "
                          f"or `kill {pid}`), then run this again.")
    job["log"].parent.mkdir(parents=True, exist_ok=True)
    backend.load(job)
    if job["at_login"]:
        _record(job["path"], f"hq service start {name}")
    return job


def stop(name: str) -> None:
    job = spec(name)
    backend.unload(job["label"])
    Path(job["path"]).unlink(missing_ok=True)
    _record(job["path"], None)


def restart(name: str) -> None:
    """Restart a loaded job in place; start one that is not loaded."""
    job = spec(name)
    if backend.info(job["label"]) is None:
        start(name)
    else:
        backend.restart(job["label"])


def status(names: list[str] | None = None) -> list[dict]:
    out = []
    for name in names or list(JOBS):
        job = spec(name)
        info = backend.info(job["label"])
        out.append({"job": name, "on": info is not None, "running": bool(info and info["running"]),
                    "pid": info and info["pid"], "last_exit": info and info["last_exit"],
                    "every": job["every"], "at_login": job["at_login"], "log": str(job["log"])})
    return out
