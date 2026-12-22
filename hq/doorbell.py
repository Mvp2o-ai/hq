"""Waking an agent whose session has stopped or paused when something arrives at its address.

Whichever process posts the message rings the recipient, through its harness adapter, so this
works with the cockpit closed. A session at work is never interrupted: its `hq wait` picks the
mail up. An idle session is rung when its harness can (`ring` in its profile). Only members of active
orchestrations are rung, so old sessions are never resurrected by a stray message.
"""
from __future__ import annotations

import os

from . import core, harness, seat, state
from .core import HQError


def _targets(snap: state.Snapshot, to: str, sender: str):
    for o in snap.orchs.values():
        if not o.active:
            continue
        if to.startswith("@"):
            if to[1:] == o.id:
                yield from ((o, m) for m in o.members.values() if m.address != sender)
        elif to in o.members:
            yield o, o.members[to]


def _deliver(adapter_name: str | None, session: str, cwd: str | None, prompt: str,
             live: harness.Session | None) -> str | None:
    """Resume a session that is gone, ring an idle one. Returns how, or None when left alone."""
    if live is None:
        seat.resume(session, prompt, cwd, adapter_name, listed=True)
        return "resumed"
    return "rang" if harness.adapter(adapter_name).ring(live, prompt) else None


def ring_session(adapter_name: str, session: str, cwd: str | None, prompt: str) -> str | None:
    """Deliver a prompt to one session, outside any orchestration (a timed wake)."""
    sessions, _ = harness.all_sessions()
    live = next((s for s in sessions if s.session == session), None)
    try:
        return _deliver(adapter_name, session, cwd, prompt, live)
    except HQError:
        return None


def wake(snap: state.Snapshot, pairs, sender: str, prompt: str) -> list[str]:
    """Resume members whose session is gone, and ring ones between turns; leave working ones alone.
    Blocked counts: a member that asked the person still reads mail that arrives meanwhile."""
    notes = []
    for o, m in pairs:
        member_state = state.member_state(snap, m)
        if member_state not in ("paused", "stopped", "idle", "blocked"):
            continue
        if not m.session:
            notes.append(f"{m.address} has no session to resume")
            continue
        live = snap.session(m.session)
        try:
            how = _deliver(m.harness, m.session, m.cwd, prompt.format(address=m.address), live)
        except HQError as exc:
            notes.append(f"could not wake {m.address}: {exc}")
            continue
        if how is None:
            if member_state == "paused":
                notes.append(f"{m.address} is paused in an open {live.kind} session; "
                             "it reads the mail on its next turn")
            continue
        core.append({"kind": "wake", "orch": o.id, "from": sender, "to": m.address, "session": m.session})
        notes.append(f"woke {m.address} ({how} session {m.session[:8]})")
    return notes


def ring(to: str, sender: str, seq: int) -> list[str]:
    """Wake the recipients of event `seq`. The prompt names the seq: the recipient's own `hq wait`
    may have marked it read just before the ring stopped that session."""
    if os.environ.get("HQ_NO_RING"):
        return []
    snap = state.snapshot()
    return wake(snap, list(_targets(snap, to, sender)), sender,
                f"hq: {sender} sent {seq} to {{address}}. Read it with hq's `msg_read` tool (seqs [{seq}]; the "
                f"CLI: `hq msg read {seq}`), then `msg_read` for anything else unread, and carry on.")
