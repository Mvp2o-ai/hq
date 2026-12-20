"""Needle behind one call: the words of a cockpit command and the screen in, desk commands and confidence out.

Runs the fine-tuned model from settings (default ~/.hq/voice/models/cockpit-v3-18L.cact) on this Mac. The agent
is rebuilt only when the tools or facts change. Every resolution is appended to ~/.hq/voice.jsonl so misses can
be replayed into the eval and the next fine-tune.
"""
from __future__ import annotations

import json
import os
import threading
import time

from .. import core
from . import settings as settings_mod
from .cockpit import Screen

# Commands that only change what is on screen: a wrong one costs a "back to the wall". Everything else has an
# effect (answers a question, wakes agents, submits or clears a prompt, lid mode, sleep) and needs more confidence.
MOVES = {"dashboard.show", "orch.open", "window.focus", "session.open", "needs.next", "window.maximize",
         "window.restore", "view.scroll", "mic.off"}


def needed(commands: list[list], s: dict) -> float:
    return max(s["threshold"] if name in MOVES else s["threshold_effects"] for name, _ in commands)


class Resolver:
    def __init__(self, s: dict):
        self.s = s
        self.lock = threading.Lock()
        self.agent = None
        self.key = None

    def _agent(self, tools: list[dict], system: str):
        key = json.dumps([tools, system], sort_keys=True)
        if self.agent is None or key != self.key:
            os.environ.setdefault("CACTUS_TELEMETRY", "0")
            import cactus                                   # loaded on the first command, not at desk start
            if self.agent is not None:
                self.agent.close()
            path = settings_mod.model_path(self.s)
            if not path.exists():
                raise FileNotFoundError(f"no voice model at {path}")
            self.agent = cactus.Cactus(tools=tools, system=system, weights=str(path), stateless=True)
            self.key = key
        return self.agent

    def resolve(self, text: str, data: dict, view: dict) -> dict:
        """{"commands": [[name, args]...], "confidence", "act": bool, "notes", "reasoning", "ms"}"""
        screen = Screen(data, view)
        tools, system = screen.tools(), screen.facts()
        t0 = time.perf_counter()
        with self.lock:
            r = self._agent(tools, system).complete(text)
        ms = round((time.perf_counter() - t0) * 1000)
        calls = r.get("function_calls") or []
        commands, notes = screen.commands(calls)
        conf = r.get("confidence")
        out = {"said": text, "calls": calls, "commands": commands, "notes": notes, "confidence": conf,
               "reasoning": r.get("reasoning"), "ms": ms,
               "act": bool(commands) and not notes and conf is not None and conf >= needed(commands, self.s)}
        self.log({**out, "facts": system, "tools": tools, "view": view})
        return out

    @staticmethod
    def log(rec: dict) -> None:
        try:
            with open(core.home() / "voice.jsonl", "a") as f:
                f.write(json.dumps({"ts": core.iso(core.now()), **rec}) + "\n")
        except OSError:
            pass
