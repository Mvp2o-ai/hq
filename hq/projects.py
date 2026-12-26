"""Projects and their colors.

- Where a repo lives: found, not configured. Repos sit anywhere, so a name is looked up in the folders
  in HQ_DEV_DIR and projects.root (optional: one folder or a list), then where agents have worked: the
  live sessions' folders, the ones each harness's transcripts record (its profile's `transcript`), and
  the history other agent CLIs keep (HISTORY: Codex's sessions, Cursor's projects and editor windows).
- Colors: [projects.colors] in config.toml. On a Mac with the project-labels block in ~/.zshrc, each
  repo's Terminal.app profile (background, text, cursor) counts too. Any repo with none takes the next
  unused color of PALETTE, kept in ~/.hq/colors.json so it never changes; `hq color` sets one (an agent
  can, for the person). Config wins, then `hq color`, then the Terminal profile, then the palette.
"""
from __future__ import annotations

import fcntl
import glob
import json
import os
import plistlib
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote, urlparse

from . import address as addr
from . import config, core, harness
from .core import HQError

NEUTRAL = {"bg": "#1b2331", "fg": "#e8edf4", "cursor": "#e8edf4"}
_CASE = re.compile(r'^\s*([A-Za-z0-9._-]+)\)\s*profile="([^"]+)"\s*;;', re.M)


def roots() -> list[Path]:
    """Folders that hold repos, when the person named any: HQ_DEV_DIR, then projects.root."""
    named = config.get("projects.root") or []
    named = [named] if isinstance(named, str) else list(named)
    if os.environ.get("HQ_DEV_DIR"):
        named.insert(0, os.environ["HQ_DEV_DIR"])
    return [Path(r).expanduser() for r in named]


_CWD = re.compile(r'"cwd"\s*:\s*("(?:[^"\\]|\\.)*")')


def _cwd_in(path: str, size: int = 65536) -> str | None:
    """The first `"cwd": "..."` in a session file's opening bytes, at any depth (Codex nests it)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            m = _CWD.search(fh.read(size))
        return json.loads(m.group(1)) if m else None
    except (OSError, ValueError):
        return None


def _newest_per_folder(pattern: str) -> list[tuple[float, str]]:
    """(when, file): the newest file matching the glob in each folder it matches in."""
    newest: dict[str, tuple[float, str]] = {}
    for f in glob.glob(os.path.expanduser(pattern)):
        try:
            when = os.path.getmtime(f)
        except OSError:
            continue
        parent = os.path.dirname(f)
        if when > newest.get(parent, (0.0, ""))[0]:
            newest[parent] = (when, f)
    return list(newest.values())


def _decoded(name: str) -> str | None:
    """A folder from a name made of its path with every other character as `-` (Cursor's projects:
    /Users/sam/dev/agent_tts is Users-sam-dev-agent-tts), found by walking the disk."""
    def walk(base: Path, rest: str) -> Path | None:
        if not rest:
            return base
        try:
            entries = [e for e in os.scandir(base) if e.is_dir()]
        except OSError:
            return None
        for e in entries:
            enc = re.sub(r"[^A-Za-z0-9]", "-", e.name)
            if rest == enc or rest.startswith(enc + "-"):
                found = walk(Path(e.path), rest[len(enc) + 1:])
                if found:
                    return found
        return None
    found = walk(Path("/"), name)
    return str(found) if found else None


def _codex(home: str) -> list[tuple[float, str]]:
    out = []
    for f in glob.glob(os.path.join(home, "sessions", "*", "*", "*", "rollout-*.jsonl")):
        cwd = _cwd_in(f, 8192)          # session_meta, the first line, carries it
        if cwd:
            try:
                out.append((os.path.getmtime(f), cwd))
            except OSError:
                continue
    return out


def _cursor_projects(folder: str) -> list[tuple[float, str]]:
    out = []
    for p in glob.glob(os.path.join(folder, "*")):
        path = _decoded(os.path.basename(p))
        if path:
            out.append((os.path.getmtime(p), path))
    return out


def _cursor_windows(folder: str) -> list[tuple[float, str]]:
    out = []
    for f in glob.glob(os.path.join(folder, "*", "workspace.json")):
        try:
            uri = json.loads(Path(f).read_text()).get("folder") or ""
            when = os.path.getmtime(os.path.dirname(f))
        except (OSError, ValueError, AttributeError):
            continue
        if uri.startswith("file://"):
            out.append((when, unquote(urlparse(uri).path)))
    return out


# Agent CLIs hq runs no sessions for keep their own history of where they worked: (reader, folder).
HISTORY = [
    (_codex, os.environ.get("CODEX_HOME") or "~/.codex"),
    (_cursor_projects, "~/.cursor/projects"),                         # the agent: CLI and editor
    (_cursor_windows, "~/Library/Application Support/Cursor/User/workspaceStorage"),   # editor windows
]


def _history_folders() -> list[tuple[float, str]]:
    """(when, folder) for every folder an agent CLI's own records say it worked in."""
    out = []
    for profile in harness.profiles().values():
        pattern = profile.get("transcript")
        if pattern:
            out += [(when, cwd) for when, f in _newest_per_folder(pattern.replace("{session}", "*"))
                    if (cwd := _cwd_in(f))]
    for reader, folder in HISTORY:
        try:
            out += reader(os.path.expanduser(folder))
        except OSError:
            continue
    return out


_SEEN: tuple[float, list[str]] = (0.0, [])


def seen_folders() -> list[str]:
    """Folders agents have worked in, most recent first: live sessions, then transcripts. Cached a minute."""
    global _SEEN
    if time.time() - _SEEN[0] < 60:
        return _SEEN[1]
    found = _history_folders()
    try:
        found += [(time.time(), s.cwd) for s in harness.all_sessions()[0] if s.cwd]
    except Exception:              # a harness that fails to list leaves the transcripts to go on
        pass
    folders = list(dict.fromkeys(cwd for _, cwd in sorted(found, reverse=True)))
    _SEEN = (time.time(), folders)
    return folders


def _main_repo(worktree: Path) -> Path | None:
    """A linked worktree's main repo, from its .git file (gitdir: <repo>/.git/worktrees/<name>)."""
    try:
        line = (worktree / ".git").read_text().strip()
    except OSError:
        return None
    if not line.startswith("gitdir:"):
        return None
    git_dir = Path(line[7:].strip())
    git_dir = git_dir if git_dir.is_absolute() else (worktree / git_dir).resolve()
    return git_dir.parent.parent.parent if git_dir.parent.name == "worktrees" else None


def _repo_above(folder: str, repo: str) -> Path | None:
    """The repo named `repo` that holds this folder: the folder itself or a parent with a .git in it, or
    the main repo of a worktree anywhere (Cursor's and Codex's sit outside the repo)."""
    if Path(folder).name == repo and Path(folder).is_dir():
        return Path(folder)                 # a project that is not a git repo: the folder agents ran in
    for p in [Path(folder), *Path(folder).parents]:
        if (p / ".git").is_file():
            main = _main_repo(p)
            if main and main.name == repo:
                return main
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
    """repo -> {bg, fg, cursor, profile} for every repo with colors chosen for it: config, `hq color`,
    then its Terminal profile (recolor a profile in Terminal and this follows)."""
    out = {}
    terminal = profile_map()
    if terminal:
        profiles = _profiles(_terminal_prefs_mtime())
        out = {repo: {**profiles.get(profile, NEUTRAL), "profile": profile} for repo, profile in terminal.items()}
    for repo, c in _store().get("set", {}).items():
        out[repo] = {**c, "cursor": c["fg"], "profile": None}
    for repo, c in (config.get("projects.colors") or {}).items():
        out[repo] = {**NEUTRAL, "cursor": c.get("fg", NEUTRAL["fg"]), **c, "profile": None}
    return out


# 20 dark, saturated backgrounds under near-white text (each at least 7:1), in an order where neighbors
# differ most, so the first repos, the ones most often on screen together, are the easiest to tell apart.
FG = "#f5f7fa"
PALETTE = ["#a01212", "#0a5959", "#6e16c7", "#6f480c", "#124ca4", "#901084", "#0a5d13", "#8b340f",
           "#0d5675", "#981162", "#47560a", "#471fe6", "#0a5b43", "#9e123c", "#59510a", "#8512a2",
           "#325a0a", "#1b2fe6", "#0a5c2b", "#3a4250"]


def _store_path() -> Path:
    return core.home() / "colors.json"


def _store() -> dict:
    try:
        return json.loads(_store_path().read_text())
    except (OSError, ValueError):
        return {}


def _save(store: dict) -> None:
    path = _store_path()
    tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(store, indent=1, sort_keys=True))
    os.replace(tmp, path)


@contextmanager
def _changing():
    """The store, read and saved under a lock: the cockpit builds its state on several threads, and hq
    runs in several processes, each of which may give a repo its color."""
    with (core.home() / "colors.lock").open("a") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            store = _store()
            yield store
            _save(store)
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def palette_color(repo: str, give: bool = True) -> dict | None:
    """The repo's palette color: the one it was given, else (give) the next one no repo has, round again
    after all 20, kept so it never changes. Repos are given one when an agent works in them, so the
    palette goes to repos in use, not to every folder found."""
    given = _store().get("given", {})
    if repo not in given:
        if not give:
            return None
        with _changing() as store:
            given = store.setdefault("given", {})
            if repo not in given:
                used = list(given.values())
                free = [i for i in range(len(PALETTE)) if i not in used]
                given[repo] = free[0] if free else len(given) % len(PALETTE)
    return {"bg": PALETTE[given[repo] % len(PALETTE)], "fg": FG, "cursor": FG, "profile": None}


def color(repo: str) -> dict:
    """The repo's colors: chosen (config, `hq color`, Terminal profile) or its palette color."""
    return colors().get(repo) or palette_color(repo)


def _luminance(hex_color: str) -> float:
    def channel(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5))
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast(a: str, b: str) -> float:
    """WCAG contrast ratio of two #rrggbb colors (1 to 21)."""
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


_HEX = re.compile(r"^#?([0-9a-fA-F]{6})$")


def set_color(repo: str, bg: str | None, fg: str | None = None) -> dict:
    """`hq color`: choose a repo's colors (text defaults to whichever of near-white or near-black reads
    better), or with no bg go back to its palette color. Refuses a pair too close to read (under 4.5:1)."""
    if bg is None:
        with _changing() as store:
            store.setdefault("set", {}).pop(repo, None)
        return color(repo)
    def norm(c: str) -> str:
        m = _HEX.match(c.strip())
        if not m:
            raise HQError(f"{c!r} is not a color: give it as #rrggbb.")
        return "#" + m.group(1).lower()
    bg = norm(bg)
    fg = norm(fg) if fg else max((FG, "#111418"), key=lambda f: contrast(bg, f))
    ratio = contrast(bg, fg)
    if ratio < 4.5:
        raise HQError(f"{fg} on {bg} is {ratio:.1f}:1; text needs at least 4.5:1 to read. Pick a darker or "
                      f"lighter background, or another text color.")
    with _changing() as store:
        store.setdefault("set", {})[repo] = {"bg": bg, "fg": fg}
    return color(repo)


def _repo_root(folder: str) -> Path | None:
    """The main repo holding a folder: the nearest parent with a .git, or a worktree's main repo."""
    for p in [Path(folder), *Path(folder).parents]:
        git = p / ".git"
        if git.is_dir():
            return p
        if git.is_file():
            return _main_repo(p) or p
    return None


_REPOS: tuple[float, dict[str, Path]] = (0.0, {})


def repos() -> dict[str, Path]:
    """name -> folder for every repo hq can find: the ones in projects.root, then where agents worked
    (most recent first wins a name)."""
    global _REPOS
    if _REPOS[0] == _SEEN[0] and _REPOS[1]:
        return _REPOS[1]
    out: dict[str, Path] = {}
    for root in roots():
        try:
            for e in sorted(os.scandir(root), key=lambda e: e.name):
                if e.is_dir() and os.path.exists(os.path.join(e.path, ".git")):
                    out.setdefault(e.name, Path(e.path))
        except OSError:
            continue
    for folder in seen_folders():
        repo = _repo_root(folder)
        if repo and repo.is_dir() and repo != Path.home():
            out.setdefault(repo.name, repo)
    _REPOS = (_SEEN[0], out)
    return out


def known() -> list[dict]:
    """Every project hq can find or has colors for, with its colors and folder (for starting new work)."""
    found, set_colors = repos(), colors()
    out = []
    for repo in sorted(set(found) | set(set_colors)):
        path = found.get(repo) or where(repo)
        out.append({"repo": repo, **(set_colors.get(repo) or palette_color(repo, give=False)
                                     or {**NEUTRAL, "profile": None}),
                    "path": str(path) if path else None})
    return out


@lru_cache(maxsize=512)
def of_folder(cwd: str) -> str:
    """The project a folder belongs to: its main repo's name, so worktrees count as their repo."""
    return addr.project_name(cwd) if cwd and os.path.isdir(cwd) else (Path(cwd).name if cwd else "")
