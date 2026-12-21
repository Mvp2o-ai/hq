"""The Mac's own power controls. Everything hq does to sleep goes through here.

Reading needs nothing. Changing sleep needs root for pmset:
- The safe directions (lid mode off, scheduling or cancelling a wake) go through a one-time sudoers
  grant that covers exactly those calls (`hq admin-grant`, which the person runs once with their password).
- Lid mode on is never granted: each time, macOS's admin dialog asks the person for their fingerprint or
  password. No agent can turn it on.
"""
from __future__ import annotations

import getpass
import os
import re
import subprocess
import tempfile
from datetime import datetime

from .core import HQError

PMSET = "/usr/bin/pmset"
SUDOERS = "/etc/sudoers.d/hq"
GRANT_HINT = ("hq needs its one-time admin grant for pmset. In a Terminal, run `hq admin-grant` "
              "and enter your password.")


def _out(args: list[str]) -> str:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _sudo_pmset(args: list[str]) -> None:
    try:
        done = subprocess.run(["sudo", "-n", PMSET, *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HQError(f"pmset {' '.join(args)} failed: {exc}") from exc
    if done.returncode != 0:
        if "password" in done.stderr or "not allowed" in done.stderr:
            raise HQError(GRANT_HINT)
        raise HQError(f"pmset {' '.join(args)} failed: {done.stderr.strip()}")


def lid_closed() -> bool | None:
    """True when the lid is closed; None on a Mac without one."""
    match = re.search(r'"AppleClamshellState" = (Yes|No)', _out(["ioreg", "-r", "-k", "AppleClamshellState", "-d", "4"]))
    return None if not match else match.group(1) == "Yes"


def sleep_disabled() -> bool:
    """pmset's disablesleep: when on, the Mac keeps running with the lid closed."""
    match = re.search(r"SleepDisabled\s+(\d)", _out([PMSET, "-g"]))
    return bool(match and match.group(1) == "1")


def can_turn_lid_mode_off() -> bool:
    """Whether the grant lets hq turn lid mode off without asking (checked before it is turned on)."""
    try:
        return subprocess.run(["sudo", "-n", "-l", PMSET, "-a", "disablesleep", "0"],
                              capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def set_sleep_disabled(on: bool, reason: str = "") -> None:
    if not on:
        _sudo_pmset(["-a", "disablesleep", "0"])
        return
    prompt = ("hq wants to turn on lid mode: work keeps going with the lid closed. "
              + (reason + " " if reason else "") + "Touch ID or your password allows it.")
    script = (f'do shell script "{PMSET} -a disablesleep 1" with administrator privileges '
              f'with prompt "{prompt.replace(chr(34), chr(39))}"')
    try:
        done = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HQError(f"lid mode not turned on: {exc}") from exc
    if done.returncode != 0:
        why = "you cancelled" if "-128" in done.stderr else done.stderr.strip()
        raise HQError(f"lid mode not turned on: {why}.")


def _when(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%m/%d/%y %H:%M:%S")


def schedule_wake(ts: float) -> None:
    _sudo_pmset(["schedule", "wake", _when(ts)])


def cancel_wake(ts: float) -> None:
    _sudo_pmset(["schedule", "cancel", "wake", _when(ts)])


def grant_text(user: str | None = None) -> str:
    user = user or getpass.getuser()
    # Lid mode ON is deliberately absent: it always takes the person's fingerprint or password.
    allowed = ", ".join([f"{PMSET} -a disablesleep 0", f"{PMSET} schedule wake *",
                         f"{PMSET} schedule cancel wake *"])
    return (f"# hq: timed wakes, and turning lid mode off (hq admin-grant). Turning it on is not granted.\n"
            f"{user} ALL=(root) NOPASSWD: {allowed}\n")


def install_grant() -> None:
    """Interactive: sudo asks for the password, visudo checks the file before it is installed."""
    with tempfile.NamedTemporaryFile("w", suffix=".sudoers", delete=False) as f:
        f.write(grant_text())
    try:
        for args in (["sudo", "visudo", "-cf", f.name],
                     ["sudo", "install", "-m", "0440", "-o", "root", "-g", "wheel", f.name, SUDOERS]):
            if subprocess.call(args) != 0:
                raise HQError(f"{' '.join(args[:2])} failed; nothing was installed.")
    finally:
        os.unlink(f.name)
