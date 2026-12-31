"""Transcript readers: what hq reads from a harness's conversation file, one reader per file format. A profile
names its format (`transcript_format`); a harness with none, or a format hq has no reader for, has no first
prompt, last reply or context count, and everything that uses them degrades.

Each reader gives:
- first_prompt(path): the person's (or hq's kickoff's) first words: what the session is about;
- last_reply(path): the session's last words to the person, as (an id for that reply, its text);
- context_tokens(path, spec): the tokens in the context at the latest turn (`spec` is the profile's [context]).
"""
from __future__ import annotations

import json
from pathlib import Path

TAIL = 512 * 1024


def _tail(path: Path, tail: int = TAIL) -> list[bytes]:
    try:
        with path.open("rb") as f:
            f.seek(max(0, path.stat().st_size - tail))
            return f.read().splitlines()
    except OSError:
        return []


def _head(path: Path, limit: int = 400) -> list[str]:
    try:
        with path.open() as f:
            return [line for _, line in zip(range(limit + 1), f)]
    except OSError:
        return []


def _dig(row, keys: list[str]):
    for key in keys:
        row = row.get(key) if isinstance(row, dict) else None
    return row


class ClaudeJsonl:
    """Claude Code's ~/.claude/projects/*/<session>.jsonl: one JSON object per line, typed user / assistant."""

    def first_prompt(self, path: Path) -> str:
        for line in _head(path):
            text = self.prompt_text(line)
            if text:
                return text
        return ""

    @staticmethod
    def prompt_text(line: str) -> str:
        """The person's words in one line, skipping tool results, meta lines and slash-command echoes."""
        try:
            row = json.loads(line)
        except ValueError:
            return ""
        if not isinstance(row, dict) or row.get("type") != "user" or row.get("isMeta"):
            return ""
        content = (row.get("message") or {}).get("content")
        if isinstance(content, list):
            content = " ".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
        text = " ".join(str(content or "").split())
        return "" if text.startswith("<") else text

    def last_reply(self, path: Path) -> tuple[str, str] | None:
        for line in reversed(_tail(path)):
            if b'"assistant"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            content = (row.get("message") or {}).get("content") if row.get("type") == "assistant" else None
            if not isinstance(content, list):
                continue
            text = "\n".join(c.get("text", "") for c in content
                             if isinstance(c, dict) and c.get("type") == "text").strip()
            if text:
                return str(row.get("uuid") or ""), text
        return None

    def context_tokens(self, path: Path, spec: dict) -> int | None:
        """The latest turn's prompt tokens: the fields `spec["tokens"]` of the object at `spec["usage"]`."""
        if not spec.get("usage"):
            return None
        for line in reversed(_tail(path)):
            if b'"usage"' not in line:
                continue
            try:
                usage = _dig(json.loads(line), spec["usage"])
            except ValueError:
                continue
            if isinstance(usage, dict):
                return sum(int(usage.get(k) or 0) for k in spec.get("tokens", []))
        return None


class CodexRollout:
    """Codex's ~/.codex/sessions/YYYY/MM/DD/rollout-<time>-<thread>.jsonl: one {type, payload} per line. The
    conversation is the `response_item` messages (role user / assistant); `event_msg` token_count lines carry
    the token counts."""

    @staticmethod
    def _message(line: str | bytes, role: str) -> tuple[str, str] | None:
        try:
            row = json.loads(line)
        except ValueError:
            return None
        p = row.get("payload") if isinstance(row, dict) and row.get("type") == "response_item" else None
        if not isinstance(p, dict) or p.get("type") != "message" or p.get("role") != role:
            return None
        text = "\n".join(c.get("text", "") for c in p.get("content") or []
                         if isinstance(c, dict) and c.get("type") in ("input_text", "output_text")).strip()
        return (str(p.get("id") or ""), text) if text else None

    def first_prompt(self, path: Path) -> str:
        for line in _head(path):
            said = self._message(line, "user")
            # Codex's own: <environment_context> and the like, and the repo's AGENTS.md it hands over as a message
            if said and not said[1].startswith(("<", "# AGENTS.md instructions")):
                return " ".join(said[1].split())
        return ""

    def last_reply(self, path: Path) -> tuple[str, str] | None:
        for line in reversed(_tail(path)):
            if b'"assistant"' in line:
                said = self._message(line, "assistant")
                if said:
                    return said
        return None

    def context_tokens(self, path: Path, spec: dict) -> int | None:
        """The latest token_count's `spec["usage"]` object, summed over `spec["tokens"]`."""
        if not spec.get("usage"):
            return None
        for line in reversed(_tail(path)):
            if b'"token_count"' not in line:
                continue
            try:
                usage = _dig(json.loads(line), spec["usage"])
            except ValueError:
                continue
            if isinstance(usage, dict):
                return sum(int(usage.get(k) or 0) for k in spec.get("tokens", []))
        return None


READERS = {"claude-jsonl": ClaudeJsonl(), "codex-rollout": CodexRollout()}


def reader(name: str | None):
    return READERS.get(name or "")
