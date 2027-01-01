"""Seats: putting any session into an orchestration, moving a member to another session, bringing a Terminal
session into the cockpit, and resuming a session without misfiring.

One core for every head: the CLI (`hq orch seat`, `hq bring`, `hq resume`), the MCP (generated from the CLI)
and the cockpit's actions all call these, so none of them carries rules of its own.
"""
from __future__ import annotations

import fcntl
import hashlib
import os

from . import address as addr
from . import core, harness, launch, models, outcomes, projects, review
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


def locate(session: str, harness_name: str | None = None) -> tuple[str, str | None]:
    """A stopped conversation still belongs to its original provider, even after a transfer."""
    if not session or "/" in session or "\x00" in session:
        raise HQError("give a session id.")
    rows = [e for e in reversed(core.events()) if e.get("session") == session
            and e.get("kind") in ("orch.member", "session.hidden", "session.bring") and e.get("harness")]
    owners = {e["harness"] for e in rows}
    if harness_name and owners and harness_name not in owners:
        raise HQError(f"{session} belongs to {', '.join(sorted(owners))}, not {harness_name}.")
    if not owners and not harness_name:
        for name in harness.enabled():
            adapter = harness.adapter(name)
            if hasattr(adapter, "transcript") and adapter.transcript(session):
                owners.add(name)
    if not harness_name and len(owners) > 1:
        raise HQError(f"{session} matches several providers. Specify --harness.")
    name = harness_name or next(iter(owners), harness.default())
    return name, next((e["cwd"] for e in rows if e["harness"] == name and e.get("cwd")), None)


def history(session: str, provider: str, cwd: str | None) -> dict:
    """Give the successor the source provider's actual file, never the newest file in a project."""
    source = harness.adapter(provider)
    path = source.transcript(session)
    try:
        if not path or not path.is_file():
            raise FileNotFoundError
        with path.open("rb") as stream:
            if not stream.read(1):
                raise EOFError
    except (OSError, EOFError):
        raise HQError(f"No readable transcript for {provider} session {session}. Resume it first.")
    return {"session": session, "harness": provider, "cwd": cwd, "path": str(path.resolve()),
            "format": source.p.get("transcript_format", "jsonl"), "hint": source.p.get("transcript_hint", "")}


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
    if not live and not harness_name:
        harness_name, folder = locate(session)
        cwd = cwd or folder
    if live and harness_name and live.harness != harness_name:
        raise HQError(f"{session} is running under {live.harness}, not {harness_name}.")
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
                             "role": m.role, "harness": harness_name, "session": new, "cwd": cwd or m.cwd,
                             "permission_mode": m.permission_mode, "model": m.model, "attempt": m.attempt})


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
    sessions, errors = harness.all_sessions()
    live = find(session, sessions)
    if live is None:
        # A stopped session may be missing from its provider’s live list.
        owner, folder = locate(session)
        adapter = harness.adapter(owner)
        cwd = cwd or folder
        if hasattr(adapter, "verify_resume"):
            adapter.verify_resume(session, cwd)
        if getattr(adapter, "p", {}).get("transcript"):
            if adapter.transcript(session) is None:
                raise HQError(f"no session {session}: not in `hq sessions`, and {adapter.name} has no such "
                              "conversation. Give the full id of a stopped one.")
        sid, where, harness_name = session, cwd, adapter.name
    else:
        sid, where, harness_name = live.session, cwd or live.cwd, live.harness
    old = previous = None
    if replace:
        if replace not in o.members:
            raise HQError(f"{replace} is not in {o.id}; its members: {', '.join(o.members)}.")
        m = o.members[replace]
        address, role, old = replace, m.role, m.session
        if address == o.lead:
            models.check_lead(harness_name, models.stored(harness_name, sid))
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
    if old:
        provider = m.harness or locate(old)[0]
        _check_source(provider, errors)
        if live is None:
            raise HQError(f"Resume {sid} first so it can receive the previous thread.")
        destination = harness.adapter(harness_name)
        if not running(live) and hasattr(destination, "verify_resume"):
            destination.verify_resume(sid, where)
        previous = history(old, provider, m.cwd or where)

    if old:
        outcomes.sample(m, "replaced", "incomplete")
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
        "on leading it with the orchestrate skill (\"Staffing later, replacing or taking over\"), and re-pick "
        "workers with the worker-selection skill at every staffing change. " + launch.SKILLS_AT)
    if previous:
        kickoff = launch.continue_kickoff(o, m, previous)
    kickoff = launch.for_harness(kickoff, harness_name)
    if previous and sid == me.session:
        notes.append(kickoff)
    if sid == me.session:
        notes.append(f"that is you: you are now {address}. Run `hq msg read` for its mail.")
    elif live is None:
        notes.append(f"{sid[:8]} is not running; `hq wake {address}` resumes it.")
    elif live.kind != "background":
        notes.append(bring(sid, kickoff, by=by, sessions=sessions))
    else:
        how = None
        try:
            how = harness.adapter(live.harness).ring(live, kickoff)
            notes.append(f"{how} {sid[:8]} with its kickoff" if how else
                         f"{sid[:8]} is busy; it learns its address with its next `hq whoami` or when rung.")
        except HQError as exc:
            notes.append(f"could not ring {sid[:8]}: {exc}")
        if previous and not how:
            # The inbox follows the address, so the successor cannot see mail sent by its own seat.
            sender = "hq/handoff" if by == address else by
            core.append({"kind": "message", "orch": o.id, "from": sender, "to": address,
                         "title": "Catch up on the previous session", "body": kickoff})
            notes.append("Saved the handoff in the agent's inbox.")
    return o, m, notes


def continue_member(oid: str, address: str, by: str | None = None, target: str | None = None,
                    expected: str | None = None, model: str | None = None) -> tuple[harness.Session, list[str]]:
    """Only one replacement may launch for a seat. A stale picker must not transfer the successor."""
    key = hashlib.sha256(address.encode()).hexdigest()
    with (core.home() / f"transfer-{key}.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise HQError(f"{address} is already transferring.") from None
        return _transfer(oid, address, by or addr.HUMAN, target, expected, model)


def _check_source(provider: str, errors: dict[str, str]) -> None:
    if provider not in harness.enabled():
        raise HQError(f"Enable {provider} before transferring its session.")
    if provider in errors:
        raise HQError(f"Cannot check the previous session: {errors[provider]}")


def _transfer(oid: str, address: str, by: str, target: str | None, expected: str | None, model=None):
    o = orch_mod.get(oid)
    if not o.active:
        raise HQError(f"{o.id} has ended.")
    m = o.members.get(address)
    if m is None or m.done:
        raise HQError(f"{address} is not an active member of {o.id}.")
    if by not in (addr.HUMAN, o.lead, address):
        raise HQError(f"Only {addr.NAME}, the lead or {address} may transfer this session.")
    if expected and expected != m.session:
        raise HQError("This session has changed. Open the provider picker again.")
    sessions, errors = harness.all_sessions()
    old = m.session
    was = next((s for s in sessions if s.session == old), None) if old else None
    cwd = m.cwd or (was.cwd if was else None)
    if not old or not cwd or not os.path.isdir(cwd):
        raise HQError(f"{address} has no session and folder to continue from.")
    provider = m.harness or (was.harness if was else locate(old)[0])
    _check_source(provider, errors)
    target = target or provider
    if target not in harness.enabled() or "launch" not in harness.adapter(target).can:
        raise HQError(f"{target} is not enabled for launch.")
    models.select(target, model, address == o.lead)
    previous = history(old, provider, cwd)
    source = harness.adapter(provider)
    mode = m.permission_mode
    if not mode and hasattr(source, "permission_mode"):
        mode = source.permission_mode(old)
    if provider != target and mode == "bypassPermissions":
        mode = None  # an elevated grant belongs only to its provider
    live = launch.launch_member(o, m, cwd, target, permission_mode=mode, worktree=False,
                                model=model, prompt=launch.continue_kickoff(o, m, previous))
    core.append({"kind": "member.continued", "orch": o.id, "from": by, "address": address,
                 "session": live.session, "previous": old, "source": provider, "harness": target})
    return live, [f"{address} continues in {target} session {live.session[:8]}", _vacate(old, m.project, sessions)]


def _vacate(old: str, project: str, sessions: list[harness.Session]) -> str:
    """The replaced session gives up the address (its launch-time HQ_ADDRESS no longer counts) and stops."""
    addr.bind_session(old, project)
    live = next((s for s in sessions if s.session == old), None)
    if live is None or (not running(live) and live.kind != "background"):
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
