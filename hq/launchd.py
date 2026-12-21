"""hq's background jobs on a Mac, through launchd. `hq service` is the only caller.

A job is a property list loaded into the person's login session (gui/<uid>). One loaded from
~/Library/LaunchAgents also comes back at every login; one loaded from anywhere else lasts until it
is unloaded or the person logs out.
"""
from __future__ import annotations

import os
import plistlib
import re
import subprocess
import time
from pathlib import Path

from .core import HQError

UNLOAD_WAIT = 30            # seconds to wait for a replaced job to finish stopping


def _target(label: str = "") -> str:
    return f"gui/{os.getuid()}" + (f"/{label}" if label else "")


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["launchctl", *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HQError(f"launchctl {args[0]} failed: {exc}") from exc


def login_dir() -> Path:
    return Path.home() / "Library" / "LaunchAgents"


def plist(job: dict) -> dict:
    out = {
        "Label": job["label"],
        "ProgramArguments": job["argv"],
        "EnvironmentVariables": job["env"],
        "StandardOutPath": str(job["log"]),
        "StandardErrorPath": str(job["log"]),
        "RunAtLoad": True,
        # Sessions and the keep-awake holder that a job starts outlive the job.
        "AbandonProcessGroup": True,
    }
    if job["keep_alive"]:
        out["KeepAlive"] = True
    if job["every"]:
        out["StartInterval"] = int(job["every"])
    return out


def load(job: dict) -> None:
    """Write the job's file and load it, replacing a loaded copy. RunAtLoad starts it now."""
    path = Path(job["path"])
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as f:
        plistlib.dump(plist(job), f)
    unload(job["label"])
    deadline = time.monotonic() + UNLOAD_WAIT
    while info(job["label"]) is not None and time.monotonic() < deadline:
        time.sleep(0.25)                 # a running job takes a moment to stop after bootout returns
    for _ in range(10):
        done = _launchctl("bootstrap", _target(), str(path))
        if done.returncode == 0:
            return
        time.sleep(0.5)
    raise HQError(f"launchctl could not load {path}: {(done.stderr or done.stdout).strip()}")


def unload(label: str) -> None:
    _launchctl("bootout", _target(label))          # not loaded is fine


def restart(label: str) -> None:
    done = _launchctl("kickstart", "-k", _target(label))
    if done.returncode != 0:
        raise HQError(f"launchctl could not restart {label}: {(done.stderr or done.stdout).strip()}")


def info(label: str) -> dict | None:
    """None when the job is not loaded; else whether it runs now, its pid and its last exit."""
    done = _launchctl("print", _target(label))
    if done.returncode != 0:
        return None
    state = re.search(r"^\s*state = (\S+)", done.stdout, re.M)
    pid = re.search(r"^\s*pid = (\d+)", done.stdout, re.M)
    last = re.search(r"^\s*last exit code = (.+)$", done.stdout, re.M)
    return {"running": bool(state and state.group(1) == "running"),
            "pid": int(pid.group(1)) if pid else None,
            "last_exit": last.group(1).strip() if last else None}
