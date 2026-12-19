"""The Mac's own power controls. Everything hq does to sleep goes through here.

Reading needs nothing. Changing sleep needs root for pmset, through a one-time sudoers grant that
covers exactly these pmset calls (`hq admin-grant`, which Sam runs once with his password).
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


def set_sleep_disabled(on: bool) -> None:
    _sudo_pmset(["-a", "disablesleep", "1" if on else "0"])


def _when(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%m/%d/%y %H:%M:%S")


def schedule_wake(ts: float) -> None:
    _sudo_pmset(["schedule", "wake", _when(ts)])


def cancel_wake(ts: float) -> None:
    _sudo_pmset(["schedule", "cancel", "wake", _when(ts)])


def grant_text(user: str | None = None) -> str:
    user = user or getpass.getuser()
    allowed = ", ".join([f"{PMSET} -a disablesleep 0", f"{PMSET} -a disablesleep 1",
                         f"{PMSET} schedule wake *", f"{PMSET} schedule cancel wake *"])
    return f"# hq: keep-awake, timed wakes and lid mode (hq admin-grant)\n{user} ALL=(root) NOPASSWD: {allowed}\n"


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
