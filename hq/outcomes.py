"""Local, cumulative snapshots for HQ launches. Join on attempt (worker.start seq), keep the last
sample per attempt. No prompts, summaries, transcript text or exception strings in these events.
"""
from __future__ import annotations

import json
import re

from . import core, harness
from .core import HQError

TASKS = ("implementation", "investigation", "design", "review", "testing", "documentation", "operations", "other")
REASONS = ("bounded", "easy-to-verify", "complex", "ambiguous", "high-risk", "independent-check", "availability", "other")
RESULTS = ("passed", "failed", "incomplete", "unverified")
VERDICTS = ("verified", "failed", "incomplete")


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _total(usage):
    total = _count(usage.get("total_tokens", usage.get("totalTokens")))
    if total is not None:
        return total
    fields = ("input_tokens", "output_tokens") if "input_tokens" in usage else ("inputTokens", "outputTokens")
    counts = [_count(usage.get(k)) for k in (*fields, "cache_creation_input_tokens", "cache_read_input_tokens")
              if k in fields or k in usage]
    return sum(counts) if None not in counts else None


def _model(value):
    # Allow only provider model identifiers, never arbitrary labels or text.
    if isinstance(value, str) and re.fullmatch(r"(?:gpt-|claude-|grok-)[a-z0-9.-]{1,64}|opus|sonnet", value):
        return value
    return None


def usage(provider, sessions):
    """Codex reports a running thread total. Claude may repeat a message for each content block.
    Cursor reports a result per turn. A partial transcript yields unknown where totals cannot be recovered."""
    model = None
    counts = {}
    try:
        adapter = harness.adapter(provider)
        fmt = adapter.p.get("transcript_format")
        for session in dict.fromkeys(sessions):
            path = adapter.transcript(session)
            if not path:
                return model, None
            found = False
            with path.open("rb") as stream:
                for line_no, line in enumerate(stream):
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(row, dict):
                        continue
                    kind = row.get("type")
                    if fmt == "codex-rollout":
                        data = row.get("payload")
                        if not isinstance(data, dict):
                            continue
                        if kind == "turn_context":
                            model = _model(data.get("model")) or model
                        if kind == "event_msg" and data.get("type") == "token_count":
                            totals = (data.get("info") or {}).get("total_token_usage")
                            if isinstance(totals, dict):
                                counts[session] = _total(totals)
                                found = True
                    elif fmt == "claude-jsonl" and kind == "assistant":
                        msg = row.get("message") or {}
                        if msg.get("model") == "<synthetic>":
                            continue
                        model = _model(msg.get("model")) or model
                        if not msg.get("id"):
                            return model, None
                        counts[msg["id"]] = _total(msg.get("usage") or {})
                        found = True
                    elif fmt == "cursor-stream-json":
                        if kind == "system" and row.get("subtype") == "init":
                            model = _model(row.get("model")) or model
                        if kind == "result":
                            counts[session, row.get("request_id") or line_no] = _total(row.get("usage") or {})
                            found = True
            if not found:
                return model, None
    except (OSError, HQError, AttributeError, ValueError, TypeError, RecursionError):
        return model, None
    return model, sum(counts.values()) if counts and None not in counts.values() else None


def check_tags(task, reason):
    if task is not None and task not in TASKS or reason is not None and reason not in REASONS:
        raise HQError("Use a listed task and rationale.")


def start(o, member, provider, requested, selected, task, reason):
    check_tags(task, reason)
    return core.append(dict(kind="worker.start", orch=o.id, address=member.address, lead=member.address == o.lead,
                            harness=provider, requested=requested, model=selected, task=task, rationale=reason))


def sample(member, status, result=None):
    """Only HQ-created sessions have a known baseline. Resume in place (even a changed Claude
    session id) keeps the attempt. Count unpaused wall time, excluding ended intervals on reopen."""
    if not member.attempt:
        return
    events = core.events()
    launch = next((e for e in events if e.get("kind") == "worker.start" and e.get("seq") == member.attempt), None)
    if not launch:
        return

    def check_open(rows):
        for row in reversed(rows):
            if row.get("kind") == "worker.sample" and row.get("attempt") == member.attempt:
                if row["status"] in ("done", "stopped", "removed", "transferred", "replaced"):
                    raise _AlreadyClosed
                break

    sessions = []
    active = core.parse_iso(launch["ts"])
    seconds = 0
    paused = ended = False
    for e in events[events.index(launch) + 1:]:
        if e.get("orch") != launch["orch"]:
            continue
        kind = e["kind"]
        if kind == "orch.member" and e.get("attempt") == member.attempt:
            sessions.append(e["session"])
        elif kind == "pause" and e.get("from") == member.address:
            paused = True
        elif (kind == "wake" and e.get("to") == member.address and e.get("how") != "failed"
              or kind in ("progress", "status", "message", "ask") and e.get("from") == member.address):
            paused = False
        elif kind in ("orch.end", "orch.reopen"):
            ended = kind == "orch.end"
        else:
            continue
        now = core.parse_iso(e["ts"])
        if active is not None and (paused or ended):
            seconds += max(0, now - active)
            active = None
        elif active is None and not (paused or ended):
            active = now
    if active is not None:
        seconds += max(0, int(core.now()) - active)
    observed, tokens = usage(member.harness, sessions)
    try:
        core.append(dict(kind="worker.sample", attempt=member.attempt, status=status, result=result,
                         observed=observed, tokens=tokens, usage_scope="main_thread_to_date",
                         unpaused_seconds=int(seconds)), check=check_open)
    except _AlreadyClosed:
        pass


class _AlreadyClosed(Exception):
    """A concurrent or repeated final sample cannot replace the original outcome."""
