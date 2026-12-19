"""Waking an agent whose session has stopped or paused when something arrives at its address.

Whichever process posts the message rings the recipient, through its harness adapter, so this
works with the cockpit closed. A session at work is never interrupted: its `hq wait` picks the
mail up. An idle background session is rung (harness.Claude.ring). Only members of active
orchestrations are rung, so old sessions are never resurrected by a stray message.
"""
from __future__ import annotations

import os

from . import core, harness, state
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


def wake(snap: state.Snapshot, pairs, sender: str, prompt: str) -> list[str]:
    """Resume members whose session is gone, and ring idle ones; leave working ones alone."""
    notes = []
    for o, m in pairs:
        member_state = state.member_state(snap, m)
        if member_state not in ("paused", "stopped", "idle"):
            continue
        if not m.session:
            notes.append(f"{m.address} has no session to resume")
            continue
        text = prompt.format(address=m.address)
        live = snap.session(m.session)
        try:
            adapter = harness.adapter(m.harness or "claude")
            if live is None:
                adapter.resume(m.session, text, m.cwd)
                how = "resumed"
            elif adapter.ring(live, text):
                how = "rang"
            else:
                if member_state == "paused":
                    notes.append(f"{m.address} is paused in an open {live.kind} session; "
                                 "it reads the mail on its next turn")
                continue
        except HQError as exc:
            notes.append(f"could not wake {m.address}: {exc}")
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
                f"hq: {sender} sent {seq} to {{address}}. Run `hq msg read {seq}`, then "
                "`hq msg read` for anything else unread, and carry on.")
