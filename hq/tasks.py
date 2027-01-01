"""MCP Tasks (io.modelcontextprotocol/tasks, tasks.extensions.modelcontextprotocol.io/specification/2026-07-28)
for `hq mcp --http`: a call whose answer comes later, so the person's assistant hears it without polling hq itself.

Two calls become tasks, and only when the request declares the extension:
- `ask`: the task ends when the question closes. Answered or dismissed, it is completed with that message;
  withdrawn (superseded, or the task cancelled), it is cancelled.
- `msg_send` with `await_reply`: the task ends at the first message that replies to it and is addressed to
  the sender. Later replies are only mail.

Only over HTTP (remote.py), where the caller is the person: agents on stdio are woken by the doorbell and
`hq wait`, and a task as well would hand them the same answer twice. The log is the store: a task is one
event, `{"kind": "task", "ref": <the ask's or message's seq>, "task": <id>}`, and its state is read from
the events after it, so it survives restarts and reconnects and never depends on what was read. Nothing
is deleted and nobody extra is rung.
"""
from __future__ import annotations

import uuid

from . import core
from .core import HQError

EXTENSION = "io.modelcontextprotocol/tasks"
# Replies usually come within minutes, then the wait is for a person: poll often at first, then less.
POLL_MS = ((600, 5_000), (3_600, 30_000), (None, 60_000))     # (task age in seconds up to, interval)
MISSING_CAPABILITY = -32021
TERMINAL = {"completed", "failed", "cancelled"}
NOT_FOUND = "Failed to retrieve task: Task not found"


def declared(params: dict) -> bool:
    """Whether the request's client declared the Tasks extension (every request carries its capabilities)."""
    meta = params.get("_meta")
    caps = meta.get("io.modelcontextprotocol/clientCapabilities") if isinstance(meta, dict) else None
    extensions = caps.get("extensions") if isinstance(caps, dict) else None
    return isinstance(extensions, dict) and isinstance(extensions.get(EXTENSION), dict)


def missing_capability() -> tuple[int, str, dict]:
    return (MISSING_CAPABILITY, "Missing required client capability",
            {"requiredCapabilities": {"extensions": {EXTENSION: {}}}})


def start(ref: dict) -> dict:
    """Make a task of a question or message just written; returns the task as tools/call returns it."""
    task = core.append({"kind": "task", "from": ref["from"], "ref": ref["seq"], "task": str(uuid.uuid4())})
    return {"resultType": "task", **view(task, core.events())}


def _task(events: list[dict], task_id) -> dict:
    if isinstance(task_id, str):
        for e in events:
            if e.get("kind") == "task" and e.get("task") == task_id:
                return e
    raise HQError(NOT_FOUND)


def _end(task: dict, events: list[dict]) -> tuple[dict, dict | None] | None:
    """The event that ended the task, and the message it ended with; None while it is still working."""
    ref = next(e for e in events if e["seq"] == task["ref"])
    later = [e for e in events if e["seq"] > ref["seq"]]
    if ref.get("kind") == "ask":
        # An answer or dismissal is its message then its ask.closed: the message, once written, is the end,
        # even when a withdrawal lands between the two
        for e in later:
            if e.get("kind") == "message" and ref["seq"] in (e.get("answers"), e.get("dismisses")):
                return e, e
            if e.get("kind") == "ask.closed" and e.get("ref") == ref["seq"]:
                return e, None
        return None
    for e in later:
        if e.get("kind") == "task.cancelled" and e.get("task") == task["task"]:
            return e, None
        if e.get("kind") == "message" and e.get("in_reply_to") == ref["seq"] and e.get("to") == ref["from"]:
            return e, e
    return None


def _poll_ms(task: dict) -> int:
    age = core.now() - core.parse_iso(task["ts"])
    return next(ms for limit, ms in POLL_MS if limit is None or age < limit)


def view(task: dict, events: list[dict]) -> dict:
    """The task as tasks/get returns it (DetailedTask): its status, and its result once it has one."""
    from . import mcp
    ref = next(e for e in events if e["seq"] == task["ref"])
    out = {"taskId": task["task"], "createdAt": task["ts"], "lastUpdatedAt": task["ts"], "ttlMs": None,
           "pollIntervalMs": _poll_ms(task)}
    what = f"question {ref['seq']}" if ref.get("kind") == "ask" else f"message {ref['seq']}"
    ended = _end(task, events)
    if ended is None:
        verb = "answer" if ref.get("kind") == "ask" else "reply to"
        return {**out, "status": "working", "statusMessage": f"Waiting for {ref['to']} to {verb} {what}."}
    end, message = ended
    out["lastUpdatedAt"] = end["ts"]
    if message is None:
        why = f", superseded by {end['superseded_by']}" if end.get("superseded_by") else ""
        return {**out, "status": "cancelled", "statusMessage": f"{what.capitalize()} was withdrawn{why}."
                if ref.get("kind") == "ask" else f"Stopped waiting for a reply to {what}; its mail is kept."}
    outcome = "answered" if message.get("answers") else "dismissed" if message.get("dismisses") else "replied"
    said = {"answered": f"{message['from']} answered {what}", "dismissed": f"{message['from']} dismissed {what}",
            "replied": f"{message['from']} replied to {what}"}[outcome]
    result = mcp.message_call(message, f"{said}: {message.get('title', '')}\n\n{message.get('body', '')}")
    result["structuredContent"] = {**result["structuredContent"], "outcome": outcome, "ref": ref["seq"]}
    result["resultType"] = "complete"          # a 2026-07-28 tool result carries its resultType, inline or here
    return {**out, "status": "completed", "statusMessage": said + ".", "result": result}


def get(task_id) -> dict:
    events = core.events()
    return view(_task(events, task_id), events)


def cancel(task_id) -> None:
    """Stop the task. A question is withdrawn (closed, no message, nobody rung); a wait for a reply just ends,
    and the message stays. One that already ended stays as it ended: the check runs under the log's lock."""
    task = _task(core.events(), task_id)

    def still_working(existing: list[dict]) -> None:
        if _end(task, existing) is not None:
            raise HQError("already ended")

    ref = next(e for e in core.events() if e["seq"] == task["ref"])
    event = ({"kind": "ask.closed", "from": ref["from"], "ref": ref["seq"], "withdraws": ref["seq"], "task": task["task"]}
             if ref.get("kind") == "ask" else
             {"kind": "task.cancelled", "from": ref["from"], "ref": ref["seq"], "task": task["task"]})
    try:
        core.append(event, still_working)
    except HQError:
        pass
