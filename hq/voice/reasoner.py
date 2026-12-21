"""The fallback behind Needle: a bigger model that reasons out a command Needle is unsure of or never learned.

A reasoner gets exactly what Needle got (the words, the same tools, the same screen facts) and returns tool calls
in the same shape, so `Screen.commands()` maps them to COMMANDS the same way and nothing downstream knows which one
answered. One adapter per harness, like `hq/harness.py`: Claude Code's `claude -p` now; Cursor's `cursor-agent -p`
and Codex's `codex exec` can be added to REASONERS without touching the resolver, the capture or the loop.
"""
from __future__ import annotations

import json
import subprocess
from typing import Protocol

from ..core import HQError

SCHEMA = {"type": "object", "properties": {"calls": {"type": "array", "items": {
    "type": "object", "properties": {"name": {"type": "string"}, "arguments": {"type": "object"}},
    "required": ["name", "arguments"]}}}, "required": ["calls"]}


def prompt(tools: list[dict], facts: str) -> str:
    return ("You turn one spoken voice command for a terminal dashboard into tool calls. "
            "Tools (JSON schema):\n" + json.dumps(tools) + "\nScreen: " + facts +
            "\nReturn the calls in the order asked, with only arguments the words give; use the exact enum "
            "values. If no tool fits, return no calls.")


class Reasoner(Protocol):
    name: str

    def complete(self, system: str, text: str, schema: dict) -> dict:
        """One structured answer: `system` instructions, `text` the input, the answer shaped by `schema`."""
        ...

    def calls(self, text: str, tools: list[dict], facts: str) -> list[dict]: ...


def calls_from(r: Reasoner, text: str, tools: list[dict], facts: str) -> list[dict]:
    got = r.complete(prompt(tools, facts), text, SCHEMA)
    calls = got.get("calls") if isinstance(got, dict) else None
    if not isinstance(calls, list):
        raise HQError(f"{r.name} gave no calls list.")
    return [c for c in calls if isinstance(c, dict) and isinstance(c.get("name"), str)
            and isinstance(c.get("arguments", {}), dict)]


class ClaudeP:
    """Haiku through `claude -p` on the person's login: no tools, no MCP, no settings, no session saved."""
    name = "claude"
    model = "haiku"

    def complete(self, system: str, text: str, schema: dict) -> dict:
        args = ["claude", "-p", "--model", self.model, "--no-session-persistence", "--tools", "",
                "--strict-mcp-config", "--setting-sources", "", "--system-prompt", system,
                "--json-schema", json.dumps(schema), "--output-format", "json", text]
        try:
            p = subprocess.run(args, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as exc:
            raise HQError(f"claude -p failed: {exc}") from exc
        try:
            out = json.loads(p.stdout)
            got = out.get("structured_output") or json.loads(out.get("result") or "{}")
        except ValueError as exc:
            raise HQError(f"claude -p gave no JSON: {(p.stderr or p.stdout).strip()[:200]}") from exc
        if not isinstance(got, dict):
            raise HQError("claude -p gave no object.")
        return got

    def calls(self, text: str, tools: list[dict], facts: str) -> list[dict]:
        return calls_from(self, text, tools, facts)


REASONERS: dict[str, Reasoner] = {"claude": ClaudeP()}


def get(name: str) -> Reasoner:
    if name not in REASONERS:
        raise HQError(f"no reasoner {name!r}; known: {', '.join(REASONERS)}.")
    return REASONERS[name]
