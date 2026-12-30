"""The person's settings: ~/.hq/config.toml. Optional; every key has a default.

    [human]
    handle = "sam"               # their address on the bus
    name = "Sam"                 # what prompts and the page call them

    [projects]
    root = ["~/code", "~/work"]  # optional: folders that hold repos; hq also finds them where agents worked
    [projects.colors]            # the cockpit's colors per repo; on a Mac, Terminal profiles also count
    web = { bg = "#16324f", fg = "#e8edf4" }

    [harnesses]
    enabled = ["claude", "codex"]  # agent CLIs whose sessions hq lists
    default = "claude"           # the one hq launches when nobody names one

    [desk]
    port = 4700                  # where the cockpit listens (and port + 1 its message widgets' sandbox)

    [mcp]                        # `hq mcp --http`: hq's MCP over HTTP, for its owner only (hq/remote.py)
    url = "https://you.ngrok.app"  # the public https address a tunnel gives it
    signin = "https://example.com" # the OpenID Connect issuer its owner signs in with
    port = 4710                  # where it listens on this Mac

    [attachments]
    keep = 10                    # files sent with messages: kept for this many of the latest such messages

    [wake]
    quiet = "5m"                 # how long a session must be quiet (transcript unchanged, nobody typing in
                                 # its cockpit window) before mail may restart it, for a harness that rings so

    [stall]
    quiet = "15m"                # an orchestration this quiet, nothing in it working or waiting on the person:
                                 # its lead is reminded once to have its members end properly (hq/stall.py)

    [housekeep]                  # a look across orchestrations for overlap (hq/housekeep.py)
    every = "1h"                 # how often the cockpit runs it
    model = "haiku"              # unset: the harness profile's [headless] model
    harness = "claude"           # which agent CLI runs it; unset: harnesses.default

    [intake]
    sources = ["linear"]        # which listeners `hq listen` runs; unset runs every listener
    every = "15m"                # how often the listen job runs
    receiver = "api"             # the repo whose agent sets up each new item
    harness = "claude"           # which agent CLI runs the listeners

    [listeners.github]           # a listener's settings ({{org}} in hq/listeners/github.md)
    org = "your-org"
"""
from __future__ import annotations

import tomllib

from . import core
from .core import HQError

FILE = "config.toml"
DEFAULTS = {
    "human.handle": None,      # their address on the bus; else HQ_HUMAN, else the login name
    "human.name": None,        # what prompts and the page call them; else the handle, capitalized
    "harnesses.enabled": ["claude", "codex"],   # whose sessions hq lists (hq/harnesses/*.toml, ~/.hq/harnesses)
    "harnesses.default": "claude",     # what hq launches when nobody names a harness
    "desk.port": 4700,
    "mcp.url": None,           # hq mcp --http: its public https address (the tunnel's)
    "mcp.signin": None,        # hq mcp --http: the OpenID Connect issuer its owner signs in with
    "mcp.port": 4710,
    "attachments.keep": 10,    # files sent with messages (~/.hq/attachments): kept for the latest N such messages
    "wake.quiet": "5m",        # quiet this long before mail may restart a session (doorbell.py)
    "projects.root": None,     # folders that hold repos (one or a list); repos are also found where agents worked
    "projects.colors": {},
    "stall.quiet": "15m",      # quiet this long before a stalled orchestration's lead is reminded (stall.py)
    "housekeep.every": "1h",
    "housekeep.model": None,   # else the harness profile's [headless] model
    "housekeep.harness": None, # else harnesses.default
    "intake.sources": None,
    "intake.every": "15m",
    "intake.receiver": None,   # the repo whose agent sets up each new item; required for intake
    "intake.harness": None,    # which agent CLI runs the listeners; else harnesses.default
}


def load() -> dict:
    path = core.home() / FILE
    try:
        return tomllib.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as exc:
        raise HQError(f"{path} is not valid TOML: {exc}") from exc


def get(key: str):
    """A dotted key ('intake.sources'): the person's value, else the default."""
    value = load()
    for part in key.split("."):
        if not isinstance(value, dict) or part not in value:
            return DEFAULTS[key]
        value = value[part]
    return value
