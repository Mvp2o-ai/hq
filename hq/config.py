"""The person's settings: ~/.hq/config.toml. Optional; every key has a default.

    [desk]
    port = 4700                  # where the cockpit listens

    [intake]
    sources = ["linear"]         # which listeners `hq listen` runs; unset runs every listener
    every = "15m"                # how often the listen job runs
"""
from __future__ import annotations

import tomllib

from . import core
from .core import HQError

FILE = "config.toml"
DEFAULTS = {
    "desk.port": 4700,
    "intake.sources": None,
    "intake.every": "15m",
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
