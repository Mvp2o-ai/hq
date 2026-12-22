"""Waking an agent whose session has stopped or paused when something arrives at its address.

Whichever process posts the message rings the recipient, through its harness adapter, so this
works with the cockpit closed. What a session is handed is a short notice; the mail stays on the bus.
A harness with its own queue (`[deliver]` in its profile) takes the notice into a running session,
working or idle, with nothing restarted. A session with no process running is resumed with it.
Otherwise an idle session is rung when its harness can (`ring`), and a working one reads its mail at its
next `hq wait`. Only members of active orchestrations are rung, so old sessions are never resurrected by
a stray message.

A harness that rings by restarting would pull a cockpit window out from under someone typing in it. So a
session the person is typing in there counts as a person at the keyboard: the desk marks it (`typed`), its
rings are held, and the desk delivers them once the person has stopped typing for IN_USE_FOR or closed the
window (`deliver_held`).
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import time

from . import address as addr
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
    """Resume a session that is gone, hand it to a running one. Returns how, or None when left alone."""
    if live is None:
        seat.resume(session, prompt, cwd, adapter_name, listed=True)
        return "resumed"
    return harness.adapter(adapter_name).ring(live, prompt)


def _delivers(adapter_name: str | None, live: harness.Session) -> bool:
    try:
        return harness.adapter(adapter_name).delivers(live)
    except HQError:
        return False


def ring_session(adapter_name: str, session: str, cwd: str | None, prompt: str) -> str | None:
    """Deliver a prompt to one session, outside any orchestration (a timed wake)."""
    sessions, _ = harness.all_sessions()
    live = next((s for s in sessions if s.session == session), None)
    try:
        return _deliver(adapter_name, session, cwd, prompt, live)
    except HQError:
        return None


IN_USE_FOR = 300.0         # seconds since the person last typed in a cockpit window, for it to count as in use


@contextlib.contextmanager
def _locked():
    with (core.home() / "in-use.lock").open("a") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def _load() -> dict:
    try:
        data = json.loads((core.home() / "in-use.json").read_text())
    except (OSError, ValueError):
        data = {}
    return {"typing": data.get("typing", {}), "held": data.get("held", [])}


def _save(data: dict) -> None:
    path = core.home() / "in-use.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def typed(session: str) -> None:
    """The desk: the person typed in this session's window just now."""
    with _locked():
        data = _load()
        data["typing"][session] = {"ts": time.time(), "pid": os.getpid()}
        _save(data)


def left(session: str) -> None:
    """The desk: nobody has this session's window open any more."""
    with _locked():
        data = _load()
        if data["typing"].pop(session, None) is not None:
            _save(data)


def in_use(session: str, data: dict | None = None) -> bool:
    mark = (data or _load())["typing"].get(session)
    return bool(mark) and time.time() - mark["ts"] < IN_USE_FOR and _alive(mark["pid"])


def _hold(address: str, session: str, sender: str, prompt: str) -> None:
    with _locked():
        data = _load()
        data["held"].append({"address": address, "session": session, "sender": sender, "prompt": prompt})
        _save(data)


def deliver_held() -> list[str]:
    """The desk, every refresh: rings held for a session the person has stopped using go out now, once each."""
    with _locked():
        data = _load()
        due = [h for h in data["held"] if not in_use(h["session"], data)]
        if not due:
            return []
        data["held"] = [h for h in data["held"] if h not in due]
        data["typing"] = {k: v for k, v in data["typing"].items() if in_use(k, data)}
        _save(data)
    snap = state.snapshot()
    notes = []
    for h in {h["address"]: h for h in due}.values():       # one ring each: its prompt says to read all the mail
        pairs = [(o, o.members[h["address"]]) for o in snap.orchs.values() if o.active and h["address"] in o.members]
        notes += wake(snap, pairs, h["sender"], h["prompt"])
    return notes


def wake(snap: state.Snapshot, pairs, sender: str, prompt: str) -> list[str]:
    """Resume members whose session is gone, queue the notice for ones whose harness has a queue, and
    ring ones between turns; leave other working ones to their `hq wait`. Blocked counts: a member that
    asked the person still reads mail that arrives meanwhile."""
    notes = []
    for o, m in pairs:
        member_state = state.member_state(snap, m)
        live = snap.session(m.session) if m.session else None
        queues = live is not None and _delivers(m.harness, live)
        if member_state not in ("paused", "stopped", "idle", "blocked") and not (queues and member_state == "working"):
            continue
        if not m.session:
            notes.append(f"{m.address} has no session to resume")
            continue
        if live is not None and not queues and in_use(m.session):
            _hold(m.address, m.session, sender, prompt)
            notes.append(f"{m.address} is open in the cockpit and {addr.NAME} is typing in it; it gets the mail "
                         "when they stop")
            continue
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
        core.append({"kind": "wake", "orch": o.id, "from": sender, "to": m.address, "session": m.session, "how": how})
        notes.append(f"queued the notice for {m.address} (session {m.session[:8]})" if how == "queued"
                     else f"woke {m.address} ({how} session {m.session[:8]})")
    return notes


def ring(to: str, sender: str, seq: int) -> list[str]:
    """Wake the recipients of event `seq`. The prompt names the seq: the recipient's own `hq wait`
    may have marked it read just before the ring stopped that session."""
    if os.environ.get("HQ_NO_RING"):
        return []
    held = deliver_held()                   # rings held for a window nobody types in now (the cockpit may be closed)
    snap = state.snapshot()
    return held + wake(snap, list(_targets(snap, to, sender)), sender,
                f"hq: {sender} sent {seq} to {{address}}. Read it with hq's `msg_read` tool (seqs [{seq}]; the "
                f"CLI: `hq msg read {seq}`), then `msg_read` for anything else unread, and carry on.")
