"""Projects and their colors.

- Where a repo lives: HQ_DEV_DIR, else projects.root in config.toml (default ~/Documents/dev) / <repo>.
- Colors: [projects.colors] in config.toml. On a Mac with the project-labels block in ~/.zshrc, each
  repo's Terminal.app profile (background, text, cursor) counts too; config wins for the same repo.
A repo with no colors gets the neutral look.
"""
from __future__ import annotations

import os
import plistlib
import re
import subprocess
from functools import lru_cache
from pathlib import Path

from . import address as addr
from . import config

NEUTRAL = {"bg": "#1b2331", "fg": "#e8edf4", "cursor": "#e8edf4"}
_CASE = re.compile(r'^\s*([A-Za-z0-9._-]+)\)\s*profile="([^"]+)"\s*;;', re.M)


def dev_dir() -> Path:
    return Path(os.environ.get("HQ_DEV_DIR") or config.get("projects.root")).expanduser()


def zshrc() -> Path:
    return Path(os.environ.get("HQ_ZSHRC") or Path.home() / ".zshrc")


def profile_map() -> dict[str, str]:
    """repo -> Terminal profile, from the project-labels block."""
    try:
        text = zshrc().read_text()
    except OSError:
        return {}
    start, end = text.find(">>> project-labels >>>"), text.find("<<< project-labels <<<")
    return dict(_CASE.findall(text[start:end])) if start >= 0 and end > start else {}


def _hex(blob: bytes) -> str | None:
    """An archived NSColor (Terminal's profile colors) as #rrggbb."""
    try:
        objects = plistlib.loads(blob)["$objects"]
    except (ValueError, KeyError, plistlib.InvalidFileException):
        return None
    for o in objects:
        if isinstance(o, dict) and "NSRGB" in o:
            parts = [float(x) for x in o["NSRGB"].rstrip(b"\0").split()[:3]]
            return "#" + "".join(f"{round(max(0, min(1, c)) * 255):02x}" for c in parts)
        if isinstance(o, dict) and "NSWhite" in o:
            w = float(o["NSWhite"].rstrip(b"\0").split()[0])
            return "#" + f"{round(w * 255):02x}" * 3
    return None


def _terminal_prefs_mtime() -> float:
    try:
        return (Path.home() / "Library/Preferences/com.apple.Terminal.plist").stat().st_mtime
    except OSError:
        return 0.0


@lru_cache(maxsize=4)
def _profiles(_mtime: float) -> dict[str, dict]:
    try:
        raw = subprocess.run(["defaults", "export", "com.apple.Terminal", "-"],
                             capture_output=True, timeout=10).stdout
        settings = plistlib.loads(raw).get("Window Settings", {})
    except (OSError, subprocess.SubprocessError, plistlib.InvalidFileException, ValueError):
        return {}
    out = {}
    for name, p in settings.items():
        bg, fg = _hex(p.get("BackgroundColor", b"")), _hex(p.get("TextColor", b""))
        if bg and fg:
            out[name] = {"bg": bg, "fg": fg, "cursor": _hex(p.get("CursorColor", b"")) or fg}
    return out


def colors() -> dict[str, dict]:
    """repo -> {bg, fg, cursor, profile}. Recolor a profile in Terminal and this follows."""
    out = {}
    terminal = profile_map()
    if terminal:
        profiles = _profiles(_terminal_prefs_mtime())
        out = {repo: {**profiles.get(profile, NEUTRAL), "profile": profile} for repo, profile in terminal.items()}
    for repo, c in (config.get("projects.colors") or {}).items():
        out[repo] = {**NEUTRAL, "cursor": c.get("fg", NEUTRAL["fg"]), **c, "profile": None}
    return out


def known() -> list[dict]:
    """Projects with colors, with the folder each lives in (for starting new work there)."""
    out = []
    for repo, c in sorted(colors().items()):
        path = dev_dir() / repo
        out.append({"repo": repo, **c, "path": str(path) if path.is_dir() else None})
    return out


@lru_cache(maxsize=512)
def of_folder(cwd: str) -> str:
    """The project a folder belongs to: its main repo's name, so worktrees count as their repo."""
    return addr.project_name(cwd) if cwd and os.path.isdir(cwd) else (Path(cwd).name if cwd else "")
