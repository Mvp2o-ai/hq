"""What the person does by hand from the cockpit: mark orchestrations and members done, close, stop and track sessions.

Every action is an event from the person's handle, never written as if an agent said it. Done on an orchestration or a member stops
nothing (Close out still stops and deletes); it goes through the agent's own done (verbs.stand_down, verbs.end), which
rings a member whose worktree holds unsaved work to clean it up. Stop, and done on a loose session, is the person closing it: the session
is stopped, so nothing is left idle for something to wake months later, and it is left off the wall. Stopped is not
deleted: Claude keeps the conversation, and Resume under Closed brings it back.
"""
from __future__ import annotations

from . import address as addr
from . import core, harness, projects, seat, state, verbs
from . import orch as orch_mod
from .core import HQError


def orch_done(oid: str, summary: str = "") -> tuple[orch_mod.Orch, list[str]]:
    return verbs.end(summary.strip() or f"marked done by {addr.NAME}", oid, by=addr.HUMAN)


def orch_reopen(oid: str) -> orch_mod.Orch:
    o = orch_mod.get(oid)
    if o.active:
        raise HQError(f"{oid} is still active.")
    if o.closed:
        raise HQError(f"{oid} was closed out (its sessions are removed); start a new one instead.")
    orch_mod.check_free(list(o.members), [m.session for m in o.members.values()], oid)
    core.append({"kind": "orch.reopen", "orch": oid, "from": addr.HUMAN})
    return orch_mod.get(oid)


def member_done(oid: str, address: str, summary: str = "") -> tuple[orch_mod.Orch, list[str]]:
    o = orch_mod.get(oid)
    if address not in o.members:
        raise HQError(f"{address} is not in {oid}.")
    if not o.active:
        raise HQError(f"{oid} has ended.")
    if o.members[address].done:
        raise HQError(f"{address} is already done.")
    o, _, notes = verbs.stand_down(oid, address, addr.HUMAN, summary.strip() or f"marked done by {addr.NAME}")
    return o, notes


def _live(session_ids: list[str]) -> list[harness.Session]:
    sessions, _ = harness.all_sessions()
    by_id = {s.session: s for s in sessions}
    missing = [sid for sid in session_ids if sid not in by_id]
    if missing:
        raise HQError(f"not running: {', '.join(m[:8] for m in missing)}.")
    in_tab = [by_id[sid] for sid in session_ids if by_id[sid].kind != "background"]
    if in_tab:
        raise HQError(f"open in a Terminal tab: {', '.join(s.name or s.session[:8] for s in in_tab)}. "
                      "Type /exit there (Show in Terminal finds the tab).")
    return [by_id[sid] for sid in session_ids]


def stop(session_ids: list[str]) -> list[str]:
    """Stop one or several background sessions; done on a loose session is the same thing.

    A stopped session drops out of Claude's own list, so a loose one is recorded as closed: off the wall, listed
    under Closed with Resume. A member of an active orchestration stays on its card as Stopped (Wake resumes it).
    """
    if not session_ids:
        raise HQError("stop which sessions?")
    members = {m.session for o in orch_mod.fold(core.events()).values() if o.active for m in o.members.values()}
    live = _live(list(dict.fromkeys(session_ids)))
    for s in live:
        harness.adapter(s.harness).stop(s)
        if s.session not in members:
            core.append({"kind": "session.hidden", "from": addr.HUMAN, "session": s.session, "harness": s.harness,
                         "name": s.name, "cwd": s.cwd})
    return [s.session for s in live]


def reopen_session(session_id: str) -> None:
    """Resume a closed session in the background and put it back on the wall."""
    c = state.closed_sessions(core.events()).get(session_id)
    if c is None:
        raise HQError(f"{session_id[:8]} is not a closed session.")
    now = seat.resume(session_id, None, c.get("cwd") or None, c.get("harness"))
    core.append({"kind": "session.shown", "from": addr.HUMAN, "session": now})


def track(session_id: str) -> orch_mod.Orch:
    """Make a loose session a single-agent orchestration: it gets mail, waking, a gauge and done."""
    snap = state.snapshot()
    s = snap.session(session_id)
    if s is None:
        raise HQError(f"{session_id[:8]} is not running.")
    project = projects.of_folder(s.cwd) if s.cwd else ""
    if not project:
        raise HQError(f"can't tell which project {s.cwd or 'this session'} belongs to.")
    title = s.name or f"{project} session"
    return orch_mod.adopt(title, f"Tracked from the cockpit: {title} ({s.cwd}).",
                          [{"project": addr.slug(project, 40), "session": s.session, "role": "lead",
                            "harness": s.harness, "cwd": s.cwd}], by=addr.HUMAN)
