"""The app a session runs in, and bringing it to the front.

A Claude session open outside the cockpit has a pid (`claude agents --json`). Its parent processes say which app
holds it: Terminal, iTerm2, an editor (Cursor, VS Code: the extension or its terminal), the Claude app. Terminal and
iTerm2 know each tab's tty, so showing selects the very tab; any other app is brought to the front. Showing types
nothing and ends nothing. The first call asks the person once to let hq control the app (macOS Automation).
"""
from __future__ import annotations

import re
import subprocess
from functools import lru_cache

from .core import HQError

SHOW = """on run argv
  set want to item 1 of argv
  tell application "Terminal"
    set wid to missing value
    repeat with w in windows
      set i to 0
      repeat with t in tabs of w
        set i to i + 1
        if tty of t is want then
          set wid to id of w
          set ti to i
          exit repeat
        end if
      end repeat
      if wid is not missing value then exit repeat
    end repeat
    if wid is missing value then return "none"
    -- By window id: raising a window reorders `windows`, so index-based references would point elsewhere.
    set miniaturized of window id wid to false
    set selected tab of window id wid to tab ti of window id wid
    set frontmost of window id wid to true
    activate
    -- Terminal raises the window a moment later; read back what is really in front.
    repeat 10 times
      if tty of selected tab of front window is want then exit repeat
      delay 0.1
    end repeat
    return tty of selected tab of front window
  end tell
end run"""


ITERM = """on run argv
  set want to item 1 of argv
  tell application "iTerm2"
    repeat with w in windows
      repeat with t in tabs of w
        repeat with s in sessions of t
          if tty of s is want then
            select w
            select t
            select s
            activate
            return want
          end if
        end repeat
      end repeat
    end repeat
  end tell
  return "none"
end run"""

_APP = re.compile(r"^(.*?/([^/]+)\.app)/")


@lru_cache(maxsize=256)
def host(pid: int | str) -> tuple[str | None, str | None]:
    """(app name, its bundle path) holding a process: the first parent that runs from inside an .app.
    (None, None) when none does (tmux, ssh, a script)."""
    current = str(pid)
    for _ in range(20):
        try:
            out = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", current], capture_output=True, text=True,
                                 timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return None, None
        if not out:
            return None, None
        ppid, _, comm = out.partition(" ")
        m = _APP.match(comm.strip())
        if m:
            return m.group(2), m.group(1)
        if ppid.strip() in ("0", "1", ""):
            return None, None
        current = ppid.strip()
    return None, None


def host_name(pid: int | str) -> str:
    """What the person calls the place a session is open: "Terminal", "Cursor", "Claude", or "a terminal"."""
    try:
        return host(int(pid))[0] or "a terminal"
    except (TypeError, ValueError):
        return "a terminal"


def where(pid: int | str) -> str:
    """How to end a session where it is open, in the person's words."""
    name = host_name(pid)
    if name == "a terminal":
        return "type /exit in its terminal"
    if name in ("Terminal", "iTerm2", "Warp", "Ghostty", "kitty", "Alacritty", "WezTerm", "a terminal"):
        return f"type /exit in its {name} tab"
    return f"in {name}: type /exit in it, or close that chat"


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


def show(pid: int | str) -> str:
    """Bring the session's app to the front: in Terminal or iTerm2 its very tab, in any other app the app."""
    app, path = host(int(pid))
    tty = tty_of(pid)
    if app == "iTerm2" and tty:
        out = subprocess.run(["osascript", "-e", ITERM, tty], capture_output=True, text=True, timeout=20)
        if out.returncode == 0 and out.stdout.strip() == tty:
            return "shown in iTerm2"
    if app != "Terminal" or tty is None:
        if not path:
            raise HQError("that session runs outside any app hq can bring forward (tmux or ssh?).")
        subprocess.run(["open", "-a", path], capture_output=True, timeout=20)
        return f"brought {app} to the front; the session is in one of its windows"
    try:
        out = subprocess.run(["osascript", "-e", SHOW, tty], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HQError(f"could not reach Terminal: {exc}") from exc
    if out.returncode != 0:
        raise HQError("Terminal did not answer. If macOS asked, allow hq to control Terminal "
                      f"(System Settings → Privacy & Security → Automation). {out.stderr.strip()[:200]}")
    got = out.stdout.strip()
    if got == "none":
        raise HQError(f"no Terminal tab is on {tty}. It may be in iTerm, Warp or an editor's terminal.")
    if got != tty:
        raise HQError(f"Terminal brought {got} to the front instead of {tty}.")
    return "shown in Terminal"
