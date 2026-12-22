"""Keep-awake, timed wakes and lid mode.

- `hq awake 30m "<why>"` holds the Mac awake now (60 minutes at most; ask again to extend).
- `hq awake 30m "<why>" --at 14:30` wakes the Mac at 14:30 (pmset), holds it awake for 30 minutes
  and rings the agent that asked: an agent's own timers stop counting while the Mac sleeps.
- Lid mode is the person's switch alone: turning it on takes their fingerprint or password every time (the
  macOS admin dialog), so no agent can. While it is on, closing the lid does not stop the work (pmset
  disablesleep). hq only ever turns it off: when the person does, at the battery floor, or once no agent has
  held the Mac awake for 10 minutes, so it never keeps an idle Mac running. With the lid closed and
  lid mode off, a timed wake does not fire: it is skipped and logged.
- Under 20% on battery, requests are refused, every lease is dropped and lid mode turns off.

One holder process (`hq awake-holder`, started on demand, detached) runs while anything is held,
scheduled or in lid mode, and exits when nothing is. On exit it turns lid mode off.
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
from datetime import datetime, timedelta

from . import core, mac
from .core import HQError

MAX_SECONDS = 3600
BATTERY_FLOOR = 20
TICK = 5                    # seconds; short, because sleep pauses the holder's own clock
LATE = 600                  # a timed wake found more than 10 minutes late was missed (the Mac slept through)
LID_IDLE = 600              # lid mode turns itself off after 10 minutes with nothing held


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


def _load() -> dict:
    try:
        data = json.loads(_path("awake.json").read_text())
    except (OSError, ValueError):
        data = {}
    return {"leases": data.get("leases", {}), "wakes": data.get("wakes", []),
            "lid": data.get("lid", {"on": False}), "applied": data.get("applied", False),
            "last_held": data.get("last_held", 0.0), "problem": data.get("problem")}


def _save(data: dict) -> None:
    _path("awake.json").write_text(json.dumps(data, indent=1))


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


def parse_at(value: str, at: float | None = None) -> float:
    """'14:30' (today, or tomorrow once past), '+2h', or '2026-12-20 07:00', local time."""
    at = core.now() if at is None else at
    value = value.strip()
    if value.startswith("+"):
        return at + core.parse_duration(value[1:])
    base = datetime.fromtimestamp(at)
    for fmt in ("%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M"):
        try:
            parsed = datetime.strptime(value, fmt)
        except ValueError:
            continue
        if fmt == "%H:%M":
            parsed = base.replace(hour=parsed.hour, minute=parsed.minute, second=0, microsecond=0)
            if parsed.timestamp() <= at:
                parsed += timedelta(days=1)
        if parsed.timestamp() <= at:
            raise HQError(f"{value} is in the past.")
        return parsed.timestamp()
    raise HQError(f"not a time: {value!r}. Use 14:30, +2h, or 2026-12-20 07:00.")


# ----- Requests -----------------------------------------------------------------


def request(address: str, seconds: float, reason: str) -> dict:
    if not reason.strip():
        raise HQError("say why: hq awake 30m \"waiting on the voice worker deploy\"")
    low = _too_low()
    if low:
        raise HQError(f"refused: {low}. Plug the Mac in to keep it awake.")
    seconds = min(seconds, MAX_SECONDS)
    at = core.now()
    with _locked():
        data = _load()
        data["leases"] = _live(data["leases"], at)
        data["leases"][address] = {"until": at + seconds, "reason": reason.strip(), "since": at}
        data["last_held"] = at
        _save(data)
    core.append({"kind": "awake", "from": address, "minutes": round(seconds / 60), "reason": reason.strip(),
                 "until": core.iso(at + seconds)})
    _ensure_holder()
    return status()


def schedule(address: str, when: float, seconds: float, reason: str, session: str | None,
             harness_name: str | None, cwd: str | None) -> dict:
    """Wake the Mac at `when`, hold it awake for `seconds`, and ring the requester's session."""
    if not reason.strip():
        raise HQError("say why: hq awake 30m \"check the deploy\" --at 14:30")
    mac.schedule_wake(when)
    wake = {"address": address, "at": when, "seconds": min(seconds, MAX_SECONDS), "reason": reason.strip(),
            "session": session, "harness": harness_name, "cwd": cwd}
    with _locked():
        data = _load()
        data["wakes"].append(wake)
        _save(data)
    core.append({"kind": "awake.scheduled", "from": address, "at": core.iso(when),
                 "minutes": round(wake["seconds"] / 60), "reason": wake["reason"]})
    _ensure_holder()
    return status()


def release(address: str, why: str = "released") -> bool:
    """Drop the address's lease and its pending timed wakes."""
    with _locked():
        data = _load()
        held = data["leases"].pop(address, None)
        dropped = [w for w in data["wakes"] if w["address"] == address]
        data["wakes"] = [w for w in data["wakes"] if w["address"] != address]
        _save(data)
    for w in dropped:
        try:
            mac.cancel_wake(w["at"])
        except HQError:
            pass        # an uncancelled wake only wakes the Mac; the holder no longer acts on it
    if held is not None or dropped:
        core.append({"kind": "awake.released", "from": address, "why": why})
    return held is not None or bool(dropped)


def release_all(by: str) -> list[str]:
    """Let the Mac sleep: drop every hold and pending timed wake (the person, from the cockpit)."""
    addresses = set(_load()["leases"]) | {w["address"] for w in _load()["wakes"]}
    for a in sorted(addresses):
        release(a, f"released by {by}")
    return sorted(addresses)


def set_lid(on: bool, by: str) -> dict:
    """Lid mode. On asks the person through the macOS admin dialog (fingerprint or password) every time;
    if they cancel, lid mode stays off. Off needs nothing from them."""
    if on:
        low = _too_low()
        if low:
            raise HQError(f"refused: {low}. Plug the Mac in first.")
        if not mac.can_turn_lid_mode_off():
            raise HQError("not turned on: hq could not turn it off again by itself. " + mac.GRANT_HINT)
        mac.set_sleep_disabled(True)
        with _locked():
            data = _load()
            data.update(lid={"on": True, "by": by, "ts": core.iso(core.now())}, applied=True,
                        last_held=core.now(), problem=None)
            _save(data)
        core.append({"kind": "lid", "from": by, "on": True})
        _ensure_holder()
    else:
        _lid_off(by, "turned off")
    return status()


def _lid_off(by: str, why: str) -> None:
    with _locked():
        data = _load()
        was_on = data["lid"].get("on") or data["applied"]
        data["lid"] = {"on": False, "by": by, "ts": core.iso(core.now()), "why": why}
        if data["applied"]:
            try:
                mac.set_sleep_disabled(False)
                data["applied"], data["problem"] = False, None
            except HQError as exc:
                data["problem"] = f"lid mode could not be turned off: {exc}"
        _save(data)
    if was_on:
        core.append({"kind": "lid", "from": by, "on": False, "why": why})


def status() -> dict:
    _reconcile()
    at = core.now()
    data = _load()
    leases = _live(data["leases"], at)
    out = {"awake": bool(leases), "lid_mode": bool(data["applied"]),
           "lid_off_why": None if data["applied"] else data["lid"].get("why"),
           "problem": data.get("problem"),
           "holder_running": _holder_alive(),
           "leases": [{"address": a, "until": core.iso(l["until"]), "reason": l["reason"]}
                      for a, l in sorted(leases.items(), key=lambda kv: -kv[1]["until"])],
           "wakes": [{"address": w["address"], "at": core.iso(w["at"]), "minutes": round(w["seconds"] / 60),
                      "reason": w["reason"]} for w in sorted(data["wakes"], key=lambda w: w["at"])]}
    if leases:
        out["until"] = core.iso(max(l["until"] for l in leases.values()))
    return out


# ----- Lid mode housekeeping ---------------------------------------------------------


def _reconcile() -> None:
    """If hq left lid mode on and no holder is running to watch it, turn it off."""
    if _load()["applied"] and not _holder_alive() and not os.environ.get("HQ_NO_HOLDER"):
        _lid_off("hq", "its holder had stopped")


def tick() -> bool:
    """One holder pass. Returns False once nothing is held, scheduled or in lid mode."""
    at = core.now()
    low = _too_low()
    due, dropped = [], []
    with _locked():
        data = _load()
        data["leases"] = _live(data["leases"], at)
        if low:
            dropped, data["leases"] = list(data["leases"]), {}
        if data["leases"]:
            data["last_held"] = at
        due = [w for w in data["wakes"] if w["at"] <= at]
        data["wakes"] = [w for w in data["wakes"] if w["at"] > at]
        _save(data)
    for a in dropped:
        core.append({"kind": "awake.released", "from": a, "why": f"battery floor: {low}"})
    for w in due:
        _fire(w, at, low, bool(data["applied"]))
    data = _load()
    if data["applied"]:
        if low:
            _lid_off("hq", f"battery floor: {low}")
        elif not _live(data["leases"], core.now()) and at - data["last_held"] >= LID_IDLE:
            _lid_off("hq", f"no agent held the Mac awake for {LID_IDLE // 60} minutes")
    data = _load()
    return bool(_live(data["leases"], core.now()) or data["wakes"] or data["applied"])


def _fire(w: dict, at: float, low: str | None, lid_on: bool) -> None:
    address = w["address"]
    if at - w["at"] > LATE:
        core.append({"kind": "awake.missed", "from": address, "reason": w["reason"],
                     "why": f"the Mac slept through {core.iso(w['at'])}"})
        return
    if mac.lid_closed() and not lid_on:
        core.append({"kind": "awake.skipped", "from": address, "reason": w["reason"],
                     "why": "lid closed and lid mode off"})
        return
    if low:
        core.append({"kind": "awake.skipped", "from": address, "reason": w["reason"], "why": low})
        return
    with _locked():
        data = _load()
        data["leases"][address] = {"until": at + w["seconds"], "reason": w["reason"], "since": at}
        data["last_held"] = at
        _save(data)
    core.append({"kind": "awake", "from": address, "minutes": round(w["seconds"] / 60),
                 "reason": w["reason"], "until": core.iso(at + w["seconds"]), "scheduled": True})
    if w.get("session"):
        from . import doorbell      # imported here: doorbell reads state, which reads this module
        doorbell.ring_session(w.get("harness"), w["session"], w.get("cwd"),
                              f"hq: it is {datetime.fromtimestamp(at):%H:%M}, the wake you set: {w['reason']}. "
                              f"The Mac is held awake for {core.fmt_duration(w['seconds'])}. {core.REPORT}")


# ----- The holder -------------------------------------------------------------


def _holder_alive() -> bool:
    try:
        pid = int(_path("awake-holder.pid").read_text())
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False


def _ensure_holder() -> None:
    if os.environ.get("HQ_NO_HOLDER") or _holder_alive():
        return
    log = _path("awake-holder.log").open("a")
    subprocess.Popen([sys.executable, "-m", "hq", "awake-holder"], stdout=log, stderr=log,
                     stdin=subprocess.DEVNULL, start_new_session=True,
                     cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def run_holder() -> None:
    _path("awake-holder.pid").write_text(str(os.getpid()))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    caffeinate = None
    try:
        while tick():
            held = _live(_load()["leases"], core.now())
            if held and (caffeinate is None or caffeinate.poll() is not None):
                caffeinate = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
            elif not held and caffeinate is not None:
                caffeinate.terminate()
                caffeinate = None
            time.sleep(TICK)
    finally:
        if caffeinate is not None:
            caffeinate.terminate()
        _path("awake-holder.pid").unlink(missing_ok=True)
        _lid_off("hq", "its holder stopped")
