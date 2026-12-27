"""Seats: putting any session into an orchestration, moving a member to another session, bringing a Terminal
session into the cockpit, and resuming a session without misfiring.

One core for every head: the CLI (`hq orch seat`, `hq bring`, `hq resume`), the MCP (generated from the CLI)
and the cockpit's actions all call these, so none of them carries rules of its own.
"""
from __future__ import annotations

import os

from . import address as addr
from . import core, harness, launch, projects, review
from . import orch as orch_mod
from .core import HQError

BRING_FOR = 3600.0          # a bring nobody finished (no /exit in the hour) is dropped


# ----- Finding a session ------------------------------------------------------

def find(ref: str, sessions: list[harness.Session] | None = None) -> harness.Session | None:
    """A listed session by its id, its handle, or an unambiguous id prefix (6 characters or more)."""
    ref = (ref or "").strip()
    if not ref:
        raise HQError("which session? Give its id (from `hq sessions`).")
    sessions = harness.all_sessions()[0] if sessions is None else sessions
    exact = [s for s in sessions if ref in (s.session, s.handle)]
    if exact:
        return exact[0]
    if len(ref) < 6:
        return None
    prefixed = [s for s in sessions if s.session.startswith(ref)]
    if len(prefixed) > 1:
        raise HQError(f"{ref} matches {len(prefixed)} sessions; give more of the id.")
    return prefixed[0] if prefixed else None


def running(s: harness.Session) -> bool:
    """Its process is alive (busy, idle or waiting), as opposed to stopped and only listed. A harness that does
    not say lists only running sessions."""
    return bool(s.process) if s.process is not None else True


# ----- Resume -----------------------------------------------------------------

def resume(session: str, prompt: str | None = None, cwd: str | None = None, harness_name: str | None = None,
           live: harness.Session | None = None, listed: bool | None = None) -> str:
    """Continue a stopped session, after checking what a hand-made `claude --bg --resume` never does: an id,
    a folder that exists, a conversation that exists, and no process already running it (Claude would
    start a copy). Returns the session id: a new one when the session continues under one (it ran in a
    Terminal tab), which then keeps the old one's address and seats."""
    session = (session or "").strip()
    if not session:
        raise HQError("resume needs a session id.")
    if cwd and not os.path.isdir(cwd):
        raise HQError(f"{session[:8]} would resume in {cwd}, which does not exist.")
    adapter = harness.adapter(harness_name or (live.harness if live else None))
    if listed is None:
        live = live or next((s for s in adapter.sessions() if s.session == session), None)
    if live is not None and running(live):
        raise HQError(f"{session[:8]} is already running; it reads its mail at its next turn. "
                      "Resuming it would start a copy.")
    if live is None and hasattr(adapter, "transcript") and adapter.p.get("transcript") \
            and adapter.transcript(session) is None:
        raise HQError(f"{adapter.name} has no conversation {session}.")
    where = cwd or (live.cwd if live else None) or None
    now = adapter.resume(session, prompt, where)
    if now and now != session:
        _moved(session, now, adapter.name, where)
        return now
    return session


def _moved(old: str, new: str, harness_name: str, cwd: str | None) -> None:
    """A session continues under a new id: it keeps its address, and its seats in active orchestrations."""
    bound = addr.bound_session(old)
    if bound:
        addr.bind_session(new, bound)
    for o in orch_mod.fold(core.events()).values():
        if not o.active:
            continue
        for m in o.members.values():
            if m.session == old:
                core.append({"kind": "orch.member", "orch": o.id, "from": m.address, "address": m.address,
                             "role": m.role, "harness": harness_name, "session": new, "cwd": cwd or m.cwd})


# ----- Seat -------------------------------------------------------------------

def seat(session: str, oid: str | None = None, project: str | None = None, name: str | None = None,
         replace: str | None = None, role: str = "member", by: str | None = None,
         cwd: str | None = None) -> tuple[orch_mod.Orch, orch_mod.Member, list[str]]:
    """Put a session into an orchestration as a new member, or in place of one (`replace`, an address).

    The replaced session is stopped (not removed) and loses the address. A background session that is between
    turns is rung with its kickoff; a session in a Terminal tab is brought into the cockpit once the person
    types /exit there. Any agent may seat any session, itself included.
    """
    me = addr.whoami()
    by = by or me.address
    events = core.events()
    o = orch_mod.get(oid, events) if oid else orch_mod.require(me, events)
    if not o.active:
        raise HQError(f"{o.id} has ended.")
    sessions, _ = harness.all_sessions()
    live = find(session, sessions)
    if live is None:
        # Claude drops a stopped session from its list; its conversation is still there to resume.
        adapter = harness.adapter()
        if adapter.p.get("transcript") if hasattr(adapter, "p") else False:
            if adapter.transcript(session) is None:
                raise HQError(f"no session {session}: not in `hq sessions`, and {adapter.name} has no such "
                              "conversation. Give the full id of a stopped one.")
        sid, where, harness_name = session, cwd, adapter.name
    else:
        sid, where, harness_name = live.session, cwd or live.cwd, live.harness
    old = None
    if replace:
        if replace not in o.members:
            raise HQError(f"{replace} is not in {o.id}; its members: {', '.join(o.members)}.")
        m = o.members[replace]
        address, role, old = replace, m.role, m.session
        if old == sid:
            raise HQError(f"{sid[:8]} already holds {address}.")
    else:
        project = project or (me.project if sid == me.session else None) or projects.of_folder(where) or me.project
        address = orch_mod.member_address(project, o.id, name)
        if address in o.members:
            raise HQError(f"{address} is already in {o.id}. Replace it (--replace {address}) or give this one "
                          f"a short name (--name review).")
    held = next((a for a, m in o.members.items() if m.session == sid), None)
    if held:
        raise HQError(f"{sid[:8]} is already {held} in {o.id}.")
    orch_mod.check_free([] if replace else [address], [sid], o.id)

    core.append({"kind": "orch.member", "orch": o.id, "from": by, "address": address, "role": role,
                 "harness": harness_name, "session": sid, "cwd": where, "base": review.head(where)})
    addr.bind_session(sid, address)
    notes = [f"seated session {sid[:8]} as {address} in {o.id}"]
    if old:
        notes.append(_vacate(old, addr.split(address)[0], sessions))
    o = orch_mod.get(o.id)
    m = o.members[address]
    kickoff = launch.member_kickoff(o, m) if m.role != "lead" else (
        f"You lead the orchestration \"{o.title}\" ({o.id}) as {address}, taken over from another session. "
        "Read it with hq's `orch_show` and `msg_read` tools (the CLI: `hq orch show`, `hq msg read`), then carry "
        "on leading it with the orchestrate skill.")
    if sid == me.session:
        notes.append(f"that is you: you are now {address}. Run `hq msg read` for its mail.")
    elif live is None:
        notes.append(f"{sid[:8]} is not running; `hq wake {address}` resumes it.")
    elif live.kind != "background":
        notes.append(bring(sid, kickoff, by=by, sessions=sessions))
    else:
        try:
            how = harness.adapter(live.harness).ring(live, kickoff)
            notes.append(f"{how} {sid[:8]} with its kickoff" if how else
                         f"{sid[:8]} is busy; it learns its address with its next `hq whoami` or when rung.")
        except HQError as exc:
            notes.append(f"could not ring {sid[:8]}: {exc}")
    return o, m, notes


def continue_member(oid: str, address: str, by: str | None = None) -> tuple[harness.Session, list[str]]:
    """A member carries on in a new session, as the person would in a terminal when the context is full: a
    fresh session in the member's own folder, told to catch up from the old one's transcript, takes the seat
    (same address: mail, status and progress carry on), and the old session is stopped."""
    o = orch_mod.get(oid)
    if not o.active:
        raise HQError(f"{o.id} has ended.")
    m = o.members.get(address)
    if m is None:
        raise HQError(f"{address} is not in {o.id}.")
    sessions, _ = harness.all_sessions()
    was = next((s for s in sessions if s.session == m.session), None) if m.session else None
    cwd = m.cwd or (was.cwd if was else None)
    if not m.session or not cwd or not os.path.isdir(cwd):
        raise HQError(f"{address} has no session and folder to continue from.")
    adapter = harness.adapter(m.harness)
    path = adapter.transcript(m.session) if hasattr(adapter, "transcript") else None
    old, project = m.session, m.project
    live = launch.launch_member(o, m, cwd, m.harness, worktree=False,
                                prompt=launch.continue_kickoff(o, m, old, str(path) if path else None))
    core.append({"kind": "member.continued", "orch": o.id, "from": by or addr.HUMAN, "address": address,
                 "session": live.session, "previous": old})
    return live, [f"{address} continues in session {live.session[:8]}", _vacate(old, project, sessions)]


def _vacate(old: str, project: str, sessions: list[harness.Session]) -> str:
    """The replaced session gives up the address (its launch-time HQ_ADDRESS no longer counts) and stops."""
    addr.bind_session(old, project)
    live = next((s for s in sessions if s.session == old), None)
    if live is None or not running(live):
        return f"the replaced session {old[:8]} was not running"
    if live.kind != "background":
        from . import terminal
        return (f"the replaced session {old[:8]} is still open ({terminal.where(live.handle)}) "
                "(it no longer holds the address)")
    try:
        harness.adapter(live.harness).stop(live)
        return f"stopped the replaced session {old[:8]} (Resume brings it back)"
    except HQError as exc:
        return f"could not stop the replaced session {old[:8]}: {exc}"


# ----- Bring a Terminal session into the cockpit ------------------------------

def bring(session: str, prompt: str | None = None, by: str | None = None,
          sessions: list[harness.Session] | None = None) -> str:
    """Ask for a session open in a Terminal tab to continue in the cockpit. The person types /exit in the tab;
    the cockpit sees it exit and resumes it in the background (with `prompt`, when one is given)."""
    live = find(session, sessions)
    if live is None:
        raise HQError(f"no session {session} is running.")
    if live.kind == "background":
        return f"{live.session[:8]} already runs in the background: open it in the cockpit."
    core.append({"kind": "session.bring", "from": by or addr.whoami().address, "session": live.session,
                 "harness": live.harness, "cwd": live.cwd, "prompt": prompt})
    from . import terminal
    return (f"end {live.name or live.session[:8]} where it is open ({terminal.where(live.handle)}); the cockpit "
            "continues it in the background (it shows \"Waiting for /exit\" until then)")


def unbring(session: str, by: str | None = None) -> None:
    core.append({"kind": "session.bring.cancel", "from": by or addr.whoami().address, "session": session})


def pending(events: list[dict] | None = None, at: float | None = None) -> dict[str, dict]:
    """session id -> its bring event, for brings asked for in the last hour and not yet done or cancelled."""
    events = core.events() if events is None else events
    at = core.now() if at is None else at
    out: dict[str, dict] = {}
    for e in events:
        kind = e.get("kind")
        if kind == "session.bring":
            out[e["session"]] = e
        elif kind in ("session.bring.cancel", "session.brought"):
            out.pop(e.get("session"), None)
    return {sid: e for sid, e in out.items() if at - core.parse_iso(e["ts"]) < BRING_FOR}


def finish_brings(sessions: list[harness.Session]) -> list[str]:
    """Resume each brought session that has left its Terminal tab. The cockpit runs this every few seconds."""
    waiting = pending()
    if not waiting:
        return []
    listed = {s.session: s for s in sessions}
    notes = []
    for sid, e in waiting.items():
        live = listed.get(sid)
        if live is not None and (live.kind != "background" or running(live)):
            continue                     # still open in its tab
        try:
            resume(sid, e.get("prompt"), e.get("cwd"), e.get("harness"), live=live, listed=True)
            text = f"brought session {sid[:8]} here"
        except HQError as exc:
            text = f"could not bring {sid[:8]} here: {exc}"
        core.append({"kind": "session.brought", "from": addr.HUMAN, "session": sid, "note": text})
        notes.append(text)
    return notes
