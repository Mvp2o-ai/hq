"""Harnesses: how hq lists, launches, resumes, rings and stops an agent CLI's sessions.

A harness is a profile, hq/harnesses/<name>.toml (~/.hq/harnesses/<name>.toml adds one or overlays a shipped
one), composed from parts. hq checks what a harness can do (`can`), never its name, and every harness, Claude
Code included, goes through the same parts:

- a session host, the profile's `style`: how its sessions run and are listed (STYLES). "managed" is a CLI that
  keeps its own background sessions (base.py, managed.py); "app-server" is a daemon speaking the app-server
  JSON-RPC protocol (appserver.py). "one-turn" runs a CLI once per prompt (oneturn.py).
- a transcript reader, `transcript_format` (transcripts.py): first prompt, last reply, context tokens.
- identity, `session_env` and `identity_env`: the variables that say which session a process is, read by
  `hq whoami` and kept out of every process hq starts (child_env).
- commands by argument template (`[commands]`), which any host uses for attach, logs, headless turns,
  connectors, MCP and plugins.

A new CLI is a profile, plus a part only when none of these fits. Nothing outside this package runs a harness's
CLI. Which harnesses are on, and which one hq uses when nobody says: [harnesses] in config.toml.
"""
from __future__ import annotations

import fnmatch
import os
import tomllib
from pathlib import Path

from .. import config, core
from ..core import HQError
from .base import STATE_WORDS, Adapter, Base, Session, connector_key, fill  # noqa: F401
from .appserver import AppServer  # noqa: F401
from .managed import Managed  # noqa: F401
from .oneturn import OneTurn
from . import transcripts  # noqa: F401

transcripts.READERS["cursor-stream-json"] = transcripts.READERS["claude-jsonl"]

STYLES: dict[str, type] = {"managed": Managed, "app-server": AppServer, "one-turn": OneTurn}
ADAPTERS: dict[str, Adapter] = {}      # adapters set in code; tests put fakes here
HQ_IDENTITY = ("HQ_ADDRESS", "HQ_NO_RING", "HQ_SESSION_ID")    # hq's own: who a process speaks as


def profile_dirs() -> list[Path]:
    return [Path(__file__).parent.parent / "harnesses", core.home() / "harnesses"]


def overlay(base: dict, local: dict) -> dict:
    """`local` over `base`: tables merge, key by key; any other value in `local` (a list included) replaces."""
    out = dict(base)
    for key, value in local.items():
        out[key] = overlay(base[key], value) if isinstance(value, dict) and isinstance(base.get(key), dict) else value
    return out


def profiles() -> dict[str, dict]:
    """A profile in ~/.hq/harnesses overlays the shipped one of the same name, so it need hold only what it
    changes and still gets every later release's other keys; one with a new name adds a harness."""
    out = {}
    for folder in profile_dirs():
        for path in sorted(folder.glob("*.toml")):
            try:
                profile = tomllib.loads(path.read_text())
            except tomllib.TOMLDecodeError as exc:
                raise HQError(f"{path} is not valid TOML: {exc}") from exc
            name = profile.get("name", path.stem)
            out[name] = overlay(out.get(name, {}), {"name": path.stem, **profile})
    return out


def names() -> list[str]:
    return sorted({*profiles(), *ADAPTERS})


def default() -> str:
    return config.get("harnesses.default")


def enabled() -> list[str]:
    return list(config.get("harnesses.enabled"))


def adapter(name: str | None = None) -> Adapter:
    name = name or default()
    if name in ADAPTERS:
        return ADAPTERS[name]
    profile = profiles().get(name)
    if profile is None:
        raise HQError(f"no harness {name!r}; known: {', '.join(names())}.")
    style = profile.get("style", "managed")
    if style not in STYLES:
        raise HQError(f"harness {name!r} is {style!r}, which hq cannot run yet (it runs: {', '.join(STYLES)}).")
    return STYLES[style](profile)


def title(name: str) -> str:
    """What people call a harness ("Claude Code"): its profile's title, else its name."""
    return (profiles().get(name) or {}).get("title") or name


def wait_refusal(name: str | None) -> str | None:
    """Why a session of this harness must not block in `hq wait` (its words for waiting), or None when it may:
    a one-turn CLI's turn stays open, and its mail queues, for as long as the wait runs."""
    profile = profiles().get(name or "") or {}
    if profile.get("style") != "one-turn":
        return None
    return profile.get("prompts", {}).get("wait_how") or "Never run `hq wait`: `pause` and end your turn."


def session_envs() -> dict[str, str]:
    """harness -> the environment variable that carries its session id inside a session."""
    return {name: p["session_env"] for name, p in profiles().items() if p.get("session_env")}


def identity_env() -> list[str]:
    """Every variable (or `PREFIX*` pattern) that says which session or agent a process is: each profile's
    `session_env` and `identity_env`, and hq's own."""
    found = [*HQ_IDENTITY]
    for p in profiles().values():
        found += [p["session_env"]] if p.get("session_env") else []
        more = p.get("identity_env", [])
        found += [more] if isinstance(more, str) else list(more)
    return [f for f in found if f.strip("*")]           # a bare "*" would take the whole environment


def child_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """`env` (default: this process's) without any session's identity: what a process hq starts on nobody's
    behalf gets (a delivery, a cockpit window, a harness's daemon). Its identity, if any, is given to it."""
    try:
        patterns = identity_env()
    except HQError:                                      # a broken profile: still drop hq's own identity
        patterns = list(HQ_IDENTITY)
    return {k: v for k, v in (os.environ if env is None else env).items()
            if not any(fnmatch.fnmatchcase(k, p) for p in patterns)}


def all_sessions() -> tuple[list[Session], dict[str, str]]:
    """Every live session from every enabled harness, plus {harness: error} for any that could not answer."""
    sessions, errors = [], {}
    for name in enabled():
        try:
            sessions.extend(adapter(name).sessions())
        except (HQError, ValueError) as exc:
            errors[name] = str(exc)
    return sessions, errors


_PROMPTS: dict[str, str] = {}


def first_prompt(s: Session) -> str:
    """A session's first prompt, kept once found (it never changes)."""
    if s.session not in _PROMPTS:
        try:
            a = adapter(s.harness)
            text = a.first_prompt(s.session) if hasattr(a, "first_prompt") else ""
        except HQError:
            text = ""
        if not text:
            return ""
        _PROMPTS[s.session] = text[:300]
    return _PROMPTS[s.session]


def last_reply(s: Session) -> tuple[str, str] | None:
    """A session's last words to the person, as (an id for that reply, its text); None when unknown."""
    try:
        a = adapter(s.harness)
    except HQError:
        return None
    return a.last_reply(s.session) if hasattr(a, "last_reply") else None
