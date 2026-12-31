"""Waking an agent whose session has stopped or paused when something arrives at its address.

Whichever process posts the message rings the recipient, through its harness adapter, so this
works with the cockpit closed. What a session is handed is a short notice; the mail stays on the bus,
and the unread mail is the queue: nothing else is kept. Tried in order:

1. A harness with its own queue (`[deliver]` in its profile) takes the notice into a running session,
   working or idle, with nothing restarted.
2. A working session reads its mail at its next `hq wait` (in the background, its harness starts a turn
   when that returns).
3. A harness that rings by restarting (`how = "restart"`), or whose queue failed to take the notice,
   restarts the session with it, but only once it is quiet: its transcript unchanged and no keystroke in
   its cockpit window for `wake.quiet` (config.toml). A restart drops any window attached to it, so it
   never happens under someone at work. A message to a quiet session rings at once; for one that is not,
   the cockpit's refresh (and the next message) rings it when it is: one ring per message.

A session with no process running is resumed with the notice: nothing is open to drop. Only members of
active orchestrations are rung, so old sessions are never resurrected by a stray message.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import time

from . import address as addr
from . import config, core, harness, seat, state
from . import orch as orch_mod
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


def _adapter(name: str | None):
    try:
        return harness.adapter(name)
    except HQError:
        return None


def ring_session(adapter_name: str, session: str, cwd: str | None, prompt: str) -> str | None:
    """Deliver a prompt to one session, outside any orchestration (a timed wake)."""
    sessions, _ = harness.all_sessions()
    live = next((s for s in sessions if s.session == session), None)
    try:
        return _deliver(adapter_name, session, cwd, prompt, live)
    except (HQError, OSError):             # a resume that can't start (its folder gone) is not delivered
        return None


# ----- Quiet: the two facts a restart waits on --------------------------------

@contextlib.contextmanager
def _locked():
    with (core.home() / "typed.lock").open("a") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def _marks() -> dict[str, float]:
    """session -> when the person last typed in its cockpit window."""
    try:
        return {k: float(v) for k, v in json.loads((core.home() / "typed.json").read_text()).items()}
    except (OSError, ValueError, AttributeError):
        return {}


def typed(session: str) -> None:
    """The desk: the person typed in this session's cockpit window just now."""
    with _locked():
        now = time.time()
        marks = {k: v for k, v in _marks().items() if now - v < 86400}
        marks[session] = now
        path = core.home() / "typed.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(marks))
        os.replace(tmp, path)


def quiet_for() -> float:
    return core.parse_duration(str(config.get("wake.quiet")))


def quiet(live: harness.Session, marks: dict[str, float] | None = None) -> bool:
    """Its transcript unchanged and no keystroke in its cockpit window for `wake.quiet`. A session whose
    transcript hq cannot read is not known to be quiet."""
    adapter = _adapter(live.harness)
    try:
        path = adapter.transcript(live.session) if adapter is not None else None
        changed = path.stat().st_mtime if path else None
    except (AttributeError, OSError):
        changed = None
    if changed is None:
        return False
    last = max(changed, (_marks() if marks is None else marks).get(live.session, 0.0))
    return time.time() - last >= quiet_for()


# ----- Ringing ----------------------------------------------------------------

def wake(snap: state.Snapshot, pairs, sender: str, prompt: str, seq: int | None = None) -> list[str]:
    """Resume members whose session is gone, queue the notice for ones whose harness has a queue, and
    ring ones between turns; leave other working ones to their `hq wait`. Blocked counts: a member that
    asked the person still reads mail that arrives meanwhile. For mail (`seq`), a ring that would restart a
    session waits until it is quiet; a wake someone asked for (`hq wake`) does not."""
    notes = []
    for o, m in pairs:
        member_state = state.member_state(snap, m)
        live = snap.session(m.session) if m.session else None
        adapter = _adapter(m.harness)
        queues = live is not None and adapter is not None and adapter.delivers(live)
        if member_state not in ("paused", "stopped", "idle", "blocked") and not (queues and member_state == "working"):
            continue
        if not m.session:
            notes.append(f"{m.address} has no session to resume")
            continue
        if seq is not None and live is not None and adapter is not None and adapter.restarts(live) \
                and not quiet(live):
            notes.append(f"{m.address} is rung once its session has been quiet for "
                         f"{core.fmt_duration(quiet_for())} (a ring restarts it)")
            continue
        try:
            how = _deliver(m.harness, m.session, m.cwd, prompt.format(address=m.address), live)
        except HQError as exc:
            if queues and seq is not None:
                core.append({"kind": "wake", "orch": o.id, "from": sender, "to": m.address, "session": m.session,
                             "how": "failed", "seq": seq})
                notes.append(f"could not queue the notice for {m.address}: {exc}. It is restarted with it once "
                             "its session is quiet")
            else:
                notes.append(f"could not wake {m.address}: {exc}")
            continue
        if how is None:
            where = (f"in an open {live.kind} session, which hq does not ring" if live.kind == "interactive"
                     else "and cannot be rung now")
            notes.append(f"{m.address} is {member_state} {where}; it reads the mail on its next turn")
            continue
        core.append({"kind": "wake", "orch": o.id, "from": sender, "to": m.address, "session": m.session, "how": how,
                     **({"seq": seq} if seq is not None else {})})
        notes.append(f"queued the notice for {m.address} (session {m.session[:8]})" if how == "queued"
                     else f"woke {m.address} ({how} session {m.session[:8]})")
    return notes


def notice(sender: str, seq: int) -> str:
    """What a session is handed for message `seq`. It names the seq: the recipient's own `hq wait` may have
    marked it read just before."""
    return (f"hq: {sender} sent {seq} to {{address}}. Read it with hq's `msg_read` tool (seqs [{seq}]; the "
            f"CLI: `hq msg read {seq}`), then `msg_read` for anything else unread, and carry on. {core.REPORT}")


def ring(to: str, sender: str, seq: int) -> list[str]:
    """Wake the recipients of event `seq`."""
    if os.environ.get("HQ_NO_RING"):
        return []
    earlier = ring_quiet()                  # rings waiting for a session to go quiet (the cockpit may be closed)
    snap = state.snapshot()
    return earlier + wake(snap, list(_targets(snap, to, sender)), sender, notice(sender, seq), seq)


def ring_quiet(events: list[dict] | None = None) -> list[str]:
    """The cockpit, every refresh: a member with unread mail it was not rung for, whose ring restarts its
    session (its harness rings that way, or its queue failed to take the notice), is rung now if the session
    is quiet. Once per message: the ring is recorded with the newest seq it covers, whatever its outcome."""
    from . import bus                        # imported here: bus imports this module
    events = core.events() if events is None else events
    rung: dict[str, int] = {}
    failed: dict[str, int] = {}
    for e in events:
        if e.get("kind") == "wake" and e.get("seq"):
            into = failed if e.get("how") == "failed" else rung
            into[e["to"]] = max(into.get(e["to"], 0), e["seq"])
    due = []
    for o in orch_mod.fold(events).values():
        if not o.active:
            continue
        for m in o.members.values():
            adapter = _adapter(m.harness)
            if m.done or not m.session or adapter is None:
                continue
            after_failure = failed.get(m.address, 0) > rung.get(m.address, 0)
            if not after_failure and "deliver" in adapter.can:
                continue                     # its queue took every notice it was handed
            project, task = addr.split(m.address)
            me = addr.Identity(m.address, project, task, "session", m.session, m.harness, m.cwd or "")
            new = [e for e in bus.unread(me, events) if e["seq"] > rung.get(m.address, 0)]
            if new:
                due.append((o, m, adapter, new[-1], after_failure))
    if not due:
        return []
    snap = state.snapshot(events)
    marks, notes = _marks(), []
    for o, m, adapter, last, after_failure in due:
        live = snap.session(m.session)
        if live is None or live.process == "" or not quiet(live, marks):
            continue                         # gone: the next message resumes it; at work: not yet
        if not after_failure and not adapter.restarts(live):
            continue
        try:
            adapter.restart(live, notice(last["from"], last["seq"]).format(address=m.address))
        except HQError as exc:
            notes.append(f"could not wake {m.address}: {exc}")
            how = "restart failed"
        else:
            notes.append(f"woke {m.address} (restarted quiet session {m.session[:8]})")
            how = "restarted"
        core.append({"kind": "wake", "orch": o.id, "from": last["from"], "to": m.address, "session": m.session,
                     "how": how, "seq": last["seq"]})
    return notes
