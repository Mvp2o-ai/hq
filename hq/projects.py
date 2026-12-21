"""Projects and their colors.

- Where a repo lives: found, not configured. Repos sit anywhere, so a name is looked up in the folders
  in HQ_DEV_DIR and projects.root (optional: one folder or a list), then where agents have worked: the
  live sessions' folders and the ones each harness's transcripts record (its profile's `transcript`).
- Colors: [projects.colors] in config.toml. On a Mac with the project-labels block in ~/.zshrc, each
  repo's Terminal.app profile (background, text, cursor) counts too; config wins for the same repo.
A repo with no colors gets the neutral look.
"""
from __future__ import annotations

import glob
import json
import os
import plistlib
import re
import subprocess
import time
from functools import lru_cache
from pathlib import Path

from . import address as addr
from . import config, harness

NEUTRAL = {"bg": "#1b2331", "fg": "#e8edf4", "cursor": "#e8edf4"}
_CASE = re.compile(r'^\s*([A-Za-z0-9._-]+)\)\s*profile="([^"]+)"\s*;;', re.M)


def roots() -> list[Path]:
    """Folders that hold repos, when the person named any: HQ_DEV_DIR, then projects.root."""
    named = config.get("projects.root") or []
    named = [named] if isinstance(named, str) else list(named)
    if os.environ.get("HQ_DEV_DIR"):
        named.insert(0, os.environ["HQ_DEV_DIR"])
    return [Path(r).expanduser() for r in named]


def _transcript_folders() -> list[tuple[float, str]]:
    """(when, folder) for every folder a harness's transcripts say a session ran in: each transcript
    folder's newest file, its first lines carrying `cwd`."""
    out = []
    for profile in harness.profiles().values():
        pattern = profile.get("transcript")
        if not pattern:
            continue
        newest: dict[str, tuple[float, str]] = {}
        for f in glob.glob(os.path.expanduser(pattern.replace("{session}", "*"))):
            try:
                when = os.path.getmtime(f)
            except OSError:
                continue
            parent = os.path.dirname(f)
            if when > newest.get(parent, (0.0, ""))[0]:
                newest[parent] = (when, f)
        for when, f in newest.values():
            try:
                with open(f, encoding="utf-8", errors="replace") as fh:
                    for _, line in zip(range(20), fh):
                        cwd = json.loads(line).get("cwd") if '"cwd"' in line else None
                        if cwd:
                            out.append((when, cwd))
                            break
            except (OSError, ValueError, AttributeError):
                continue
    return out


_SEEN: tuple[float, list[str]] = (0.0, [])


def seen_folders() -> list[str]:
    """Folders agents have worked in, most recent first: live sessions, then transcripts. Cached a minute."""
    global _SEEN
    if time.time() - _SEEN[0] < 60:
        return _SEEN[1]
    found = _transcript_folders()
    try:
        found += [(time.time(), s.cwd) for s in harness.all_sessions()[0] if s.cwd]
    except Exception:              # a harness that fails to list leaves the transcripts to go on
        pass
    folders = list(dict.fromkeys(cwd for _, cwd in sorted(found, reverse=True)))
    _SEEN = (time.time(), folders)
    return folders


def _repo_above(folder: str, repo: str) -> Path | None:
    """The repo named `repo` that holds this folder: the folder itself or a parent (a worktree inside the
    repo counts), with a .git in it."""
    for p in [Path(folder), *Path(folder).parents]:
        if p.name == repo and (p / ".git").exists():
            return p
    return None


def where(repo: str) -> Path | None:
    """The folder of the repo named `repo`: in a named root, else where agents last worked in it."""
    if not repo:
        return None
    for root in roots():
        if (root / repo).is_dir():
            return root / repo
    for folder in seen_folders():
        found = _repo_above(folder, repo)
        if found and found.is_dir():
            return found
    return None


def where_text() -> str:
    """Where repos are found, for prompts that send an agent to one."""
    return "`hq where <project>` prints a repo's folder"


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
        path = where(repo)
        out.append({"repo": repo, **c, "path": str(path) if path else None})
    return out


@lru_cache(maxsize=512)
def of_folder(cwd: str) -> str:
    """The project a folder belongs to: its main repo's name, so worktrees count as their repo."""
    return addr.project_name(cwd) if cwd and os.path.isdir(cwd) else (Path(cwd).name if cwd else "")
