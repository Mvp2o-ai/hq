"""hq's parts: pieces built on the core that bring their own commands and background jobs.

The core never names a part. It imports each module listed here that is present, and a part module
may have:
  JOBS                      a list of service.Job (`hq service`)
  commands(sub, cmd)        adds its commands to the CLI's subparsers (`cmd` as in cli.build_parser)

A part imports only the standard library and the core at import time; its own packages (aiohttp for
the cockpit, Cactus for voice) load when one of its commands runs. No third-party plugins: this is the
list of parts hq ships.
"""
from __future__ import annotations

import importlib
from types import ModuleType

PARTS = ("hq.intake", "hq.housekeep","hq.desk.part", "hq.voice.part", "hq.remote")


def modules() -> list[ModuleType]:
    out = []
    for name in PARTS:
        try:
            out.append(importlib.import_module(name))
        except ModuleNotFoundError as exc:
            if not name.startswith(exc.name or "\0"):     # the part is there but broken: say so
                raise
    return out


def jobs() -> list:
    return [job for m in modules() for job in getattr(m, "JOBS", [])]


def add_commands(sub, cmd) -> None:
    for m in modules():
        if hasattr(m, "commands"):
            m.commands(sub, cmd)
