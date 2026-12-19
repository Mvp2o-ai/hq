"""Keep-awake: agents ask for time, hq holds the Mac awake until the latest request expires.

One holder process (`hq awake-holder`, started on demand, detached) runs `caffeinate -i` for as
long as any lease is live and checks the leases and the battery every 30 seconds. Each lease is at
most 60 minutes and can be renewed. Under 20% on battery, requests are refused and the holder drops
every lease. Nothing runs when nobody holds a lease.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
from contextlib import contextmanager

from . import core
from .core import HQError

MAX_SECONDS = 3600
BATTERY_FLOOR = 20
CHECK_EVERY = 30


def _path(name: str):
    return core.home() / name


@contextmanager
def _locked():
    with _path("awake.lock").open("a") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def _load() -> dict[str, dict]:
    try:
        return json.loads(_path("awake.json").read_text())
    except (OSError, ValueError):
        return {}


def _save(leases: dict[str, dict]) -> None:
    _path("awake.json").write_text(json.dumps(leases, indent=1))


def battery() -> tuple[bool, int | None]:
    """(on battery, percent). A Mac without a battery reports (False, None)."""
    override = os.environ.get("HQ_BATTERY")          # tests: "battery:15" or "ac:80"
    if override:
        source, _, pct = override.partition(":")
        return source == "battery", int(pct) if pct else None
    try:
        out = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return False, None
    match = re.search(r"(\d+)%", out)
    return "Battery Power" in out, int(match.group(1)) if match else None


def _too_low() -> str | None:
    on_battery, pct = battery()
    if on_battery and pct is not None and pct < BATTERY_FLOOR:
        return f"on battery at {pct}% (floor {BATTERY_FLOOR}%)"
    return None


def _live(leases: dict[str, dict], at: float) -> dict[str, dict]:
    return {a: l for a, l in leases.items() if l["until"] > at}


def request(address: str, seconds: float, reason: str) -> dict:
    if not reason.strip():
        raise HQError("say why: hq awake 30m \"waiting on the voice worker deploy\"")
    low = _too_low()
    if low:
        raise HQError(f"refused: {low}. Plug the Mac in to keep it awake.")
    seconds = min(seconds, MAX_SECONDS)
    at = core.now()
    with _locked():
        leases = _live(_load(), at)
        leases[address] = {"until": at + seconds, "reason": reason.strip(), "since": at}
        _save(leases)
    core.append({"kind": "awake", "from": address, "minutes": round(seconds / 60), "reason": reason.strip(),
                 "until": core.iso(at + seconds)})
    _ensure_holder()
    return status()


def release(address: str, why: str = "released") -> bool:
    with _locked():
        leases = _load()
        held = leases.pop(address, None)
        _save(leases)
        nobody_left = not _live(leases, core.now())
    if held is not None:
        core.append({"kind": "awake.released", "from": address, "why": why})
    if nobody_left:
        _stop_holder()
    return held is not None


def status() -> dict:
    at = core.now()
    leases = _live(_load(), at)
    if not leases:
        return {"awake": False, "leases": []}
    until = max(l["until"] for l in leases.values())
    return {"awake": True, "until": core.iso(until), "holder_running": _holder_alive(),
            "leases": [{"address": a, "until": core.iso(l["until"]), "reason": l["reason"]}
                       for a, l in sorted(leases.items(), key=lambda kv: -kv[1]["until"])]}


# ----- The holder -------------------------------------------------------------


def _holder_alive() -> bool:
    try:
        pid = int(_path("awake-holder.pid").read_text())
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False


def _stop_holder() -> None:
    try:
        os.kill(int(_path("awake-holder.pid").read_text()), signal.SIGTERM)
    except (OSError, ValueError):
        pass


def _ensure_holder() -> None:
    if os.environ.get("HQ_NO_HOLDER") or _holder_alive():
        return
    log = _path("awake-holder.log").open("a")
    subprocess.Popen([sys.executable, "-m", "hq", "awake-holder"], stdout=log, stderr=log,
                     stdin=subprocess.DEVNULL, start_new_session=True,
                     cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def run_holder() -> None:
    _path("awake-holder.pid").write_text(str(os.getpid()))
    caffeinate = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        while True:
            low = _too_low()
            with _locked():
                leases = _live(_load(), core.now())
                if low:
                    dropped, leases = list(leases), {}
                _save(leases)
            if low:
                for a in dropped:
                    core.append({"kind": "awake.released", "from": a, "why": f"battery floor: {low}"})
            if not leases:
                return
            if caffeinate.poll() is not None:
                caffeinate = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
            time.sleep(CHECK_EVERY)
    finally:
        caffeinate.terminate()
        _path("awake-holder.pid").unlink(missing_ok=True)
