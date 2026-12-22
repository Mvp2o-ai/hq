"""Needle, then a reasoner when Needle is unsure: the words of a cockpit command and the screen in, desk commands out.

Runs the fine-tuned model from settings (default ~/.hq/voice/models/cockpit-v3-18L.cact) on this Mac. The agent
is rebuilt only when the tools or facts change. When Needle would not act, `fallback()` asks the reasoner in
settings (Haiku through `claude -p`) with the same words, tools and facts. Every resolution is appended to
~/.hq/voice.jsonl with an id; what the person did next comes back as an `outcome` record with the same id. Those pairs are
the learning loop's training data (voice/training/README.md).
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid

from .. import actions, core
from . import reasoner as reasoner_mod
from . import settings as settings_mod
from .cockpit import Screen

# Commands that are cheap to undo: moving around ("back to the wall") and clearing a prompt (Claude's Ctrl+Y brings
# it back). Everything else has an effect (answers a question, wakes agents, submits a prompt, lid mode, sleep) and
# needs more confidence.
MOVES = {"dashboard.show", "orch.open", "window.focus", "session.open", "needs.next", "window.maximize",
         "window.restore", "view.scroll", "mic.off", "prompt.clear", "voice.wrong"}
# By voice these always ask first ("Did you mean"): a misheard one would interrupt an agent at work. Each action
# says so itself (hq/actions.py).
ALWAYS_ASK = actions.ALWAYS_ASK


def asks_first(commands: list[list]) -> bool:
    return any(name in ALWAYS_ASK for name, _ in commands)


def needed(commands: list[list], s: dict) -> float:
    return max(s["threshold"] if name in MOVES else s["threshold_effects"] for name, _ in commands)


class Resolver:
    def __init__(self, s: dict):
        self.s = s
        self.lock = threading.Lock()
        self.agent = None
        self.key = None

    def _agent(self, tools: list[dict], system: str):
        key = json.dumps([tools, system, str(settings_mod.model_path(self.s))], sort_keys=True)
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
        """{"id", "commands": [[name, args]...], "confidence", "act": bool, "by", "notes", "reasoning", "ms",
        "fallback_due"}. The record keeps what `fallback()` needs; `public()` is what the page gets."""
        screen = Screen(data, view)
        learned = screen.tools(learned=True)
        # A model from a learning round was trained on the full set; the platform's round 3 knows five tools.
        tools = learned if self.s.get("model_tools") == "learned" else screen.tools()
        system = screen.facts()
        t0 = time.perf_counter()
        with self.lock:
            r = self._agent(tools, system).complete(text)
        ms = round((time.perf_counter() - t0) * 1000)
        calls = r.get("function_calls") or []
        commands, notes = screen.commands(calls)
        conf = r.get("confidence")
        act = bool(commands) and not notes and conf is not None and conf >= needed(commands, self.s) \
            and not asks_first(commands)
        out = {"id": uuid.uuid4().hex[:12], "said": text, "calls": calls, "commands": commands, "notes": notes,
               "confidence": conf, "reasoning": r.get("reasoning"), "ms": ms, "act": act, "by": "needle",
               "needle": {"calls": calls, "confidence": conf, "act": act},
               # Needle unsure, or sure about a command with an effect: the reasoner answers or confirms.
               "fallback_due": self.s.get("fallback", "claude") != "off"
               and (not act or any(name not in MOVES for name, _ in commands))}
        self.log({**out, "facts": system, "tools": tools, "tools_learned": learned, "view": view})
        out["_screen"], out["_tools"], out["_facts"] = screen, learned, system
        return out

    def fallback(self, r: dict) -> dict:
        """Ask the reasoner what Needle would not act on, or to confirm a command with an effect Needle would run.

        Unsure Needle: the reasoner's answer runs when it names real commands. Sure Needle with an effect (submit,
        answer, wake…): it runs only if the reasoner says the same; otherwise "Did you mean" offers the reasoner's
        answer, or Needle's if the reasoner has none."""
        rs = reasoner_mod.get(self.s.get("fallback", "claude"))
        t0 = time.perf_counter()
        calls = rs.calls(r["said"], r["_tools"], r["_facts"])
        ms = round((time.perf_counter() - t0) * 1000)
        commands, notes = r["_screen"].commands(calls)
        if r["act"]:                                             # confirming Needle's effect
            agree = commands == r["commands"]
            out = {**r, "ms": r["ms"] + ms, "act": agree, "by": f"needle+{rs.name}" if agree else "needle",
                   "fallback_due": False}
            if not agree and commands:
                out.update(calls=calls, commands=commands, notes=notes, confidence=None, reasoning=None, by=rs.name)
            elif not agree:
                out["notes"] = [*r["notes"], f"{rs.name} did not confirm it"]
        else:
            out = {**r, "calls": calls, "commands": commands, "notes": notes, "confidence": None, "reasoning": None,
                   "ms": r["ms"] + ms, "act": bool(commands) and not notes and not asks_first(commands),
                   "by": rs.name, "fallback_due": False}
        self.log({"id": r["id"], "fallback": {"by": rs.name, "calls": calls, "commands": commands, "notes": notes,
                                              "ms": ms}})
        return out

    def outcome(self, rid: str, what: dict) -> None:
        """What the person did after a voice command: ran it, picked it, dismissed it, or ran something else (corrected)."""
        self.log({"id": rid, "outcome": what})

    @staticmethod
    def public(r: dict) -> dict:
        return {k: v for k, v in r.items() if not k.startswith("_")}

    @staticmethod
    def log(rec: dict) -> None:
        try:
            with open(core.home() / "voice.jsonl", "a") as f:
                f.write(json.dumps({"ts": core.iso(core.now()), **rec}) + "\n")
        except OSError:
            pass
