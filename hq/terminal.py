"""Terminal.app tabs: find the tab a session runs in and bring it to the front.

A Claude session open in a Terminal tab has a pid (`claude agents --json`); `ps` gives its tty, and Terminal's
AppleScript knows each tab's tty. Showing a tab types nothing and ends nothing. The first call asks Sam once to
let hq control Terminal (macOS Automation).
"""
from __future__ import annotations

import subprocess

from .core import HQError

SHOW = """on run argv
  set want to item 1 of argv
  tell application "Terminal"
    repeat with w in windows
      repeat with t in tabs of w
        if tty of t is want then
          set selected of t to true
          set index of w to 1
          activate
          return "shown"
        end if
      end repeat
    end repeat
  end tell
  return "none"
end run"""


def tty_of(pid: int | str) -> str | None:
    """"/dev/ttys012" for a process on a terminal, else None."""
    try:
        out = subprocess.run(["ps", "-o", "tty=", "-p", str(int(pid))], capture_output=True, text=True,
                             timeout=5).stdout.strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return tty_path(out)


def tty_path(ps_tty: str) -> str | None:
    """What `ps -o tty=` prints, as Terminal names it: "ttys012" -> "/dev/ttys012"; "??" (none) -> None."""
    ps_tty = ps_tty.strip()
    if not ps_tty or ps_tty.startswith("?"):
        return None
    return ps_tty if ps_tty.startswith("/dev/") else "/dev/" + ps_tty


def show(pid: int | str) -> None:
    """Select the tab running `pid`, raise its window and bring Terminal to the front."""
    tty = tty_of(pid)
    if tty is None:
        raise HQError("that session is not on a terminal.")
    try:
        out = subprocess.run(["osascript", "-e", SHOW, tty], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HQError(f"could not reach Terminal: {exc}") from exc
    if out.returncode != 0:
        raise HQError("Terminal did not answer. If macOS asked, allow hq to control Terminal "
                      f"(System Settings → Privacy & Security → Automation). {out.stderr.strip()[:200]}")
    if out.stdout.strip() != "shown":
        raise HQError(f"no Terminal tab is on {tty}. It may be in iTerm, Warp or an editor's terminal.")
