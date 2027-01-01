"""What an agent reports about its own work: progress, status, questions, pause, done, wake."""
from __future__ import annotations

from . import address as addr
from . import awake, bus, core, doorbell, harness, review, state
from . import outcomes
from . import orch as orch_mod
from .core import HQError


def progress(pct: int, note: str) -> orch_mod.Orch:
    if not 0 <= pct <= 100:
        raise HQError("progress is a percent from 0 to 100.")
    me = addr.whoami()
    o = orch_mod.require(me)
    core.append({"kind": "progress", "orch": o.id, "from": me.address, "pct": pct, "note": note})
    return orch_mod.get(o.id)


def status(note: str) -> None:
    me = addr.whoami()
    o = orch_mod.require(me)
    core.append({"kind": "status", "orch": o.id, "from": me.address, "note": note})


def ask(question: str, blocking: bool, choices: list[str], to: str | None,
        supersedes: list[int] = ()) -> tuple[dict, list[str], list[dict]]:
    """File a question; the asks it supersedes are withdrawn once it is filed. Returns it, the doorbell's
    notes, and the asker's other questions still open, to check that none of them is this one again."""
    if not question.strip():
        raise HQError("ask what? hq ask \"<question>\"")
    me = addr.whoami()
    to = addr.validate(to or addr.HUMAN)
    o = orch_mod.of(me)
    old = [_own_question(i, me.address) for i in supersedes]
    written = core.append({"kind": "ask", "from": me.address, "to": to, "orch": o.id if o else None,
                           "question": question.strip(), "choices": choices, "blocking": blocking})
    for q in old:
        _withdraw(q, me.address, written["seq"])
    notes = [] if to == addr.HUMAN else doorbell.ring(to, me.address, written["seq"])
    others = [a for a in state.open_asks(core.events()) if a["from"] == me.address and a["seq"] != written["seq"]]
    return written, notes, others


def _own_question(ask_id: int, me: str) -> dict:
    """One of your own open questions (one hq filed for you from your last message counts)."""
    events = core.events()
    question = bus.find(ask_id, events)
    if question.get("kind") != "ask":
        raise HQError(f"{ask_id} is not a question. `hq asks` lists the open ones.")
    if question["from"] != me:
        raise HQError(f"question {ask_id} is {question['from']}'s, and you are {me}: you withdraw only your own.")
    if ask_id not in {a["seq"] for a in state.open_asks(events)}:
        raise HQError(f"question {ask_id} is already closed.")
    return question


def _withdraw(question: dict, me: str, by: int | None) -> None:
    """Closed with no message and no doorbell: the asker closes it, and nobody else is waiting on the answer."""
    core.append({"kind": "ask.closed", "from": me, "ref": question["seq"], "withdraws": question["seq"],
                 **({"superseded_by": by} if by else {})})


def withdraw(ask_ids: list[int], by: int | None = None) -> list[int]:
    """Withdraw your own open questions, as when a newer ask supersedes them: they leave every open list."""
    me = addr.whoami().address
    questions = [_own_question(i, me) for i in ask_ids]
    if by is not None:
        newer = bus.find(by, core.events())
        if newer.get("kind") != "ask" or newer["from"] != me:
            raise HQError(f"--by {by} is not a question of yours.")
        if by in ask_ids:
            raise HQError(f"question {by} cannot supersede itself.")
    for q in questions:
        _withdraw(q, me, by)
    return [q["seq"] for q in questions]


def _open_question(ask_id: int) -> tuple[dict, str]:
    """An open question and who closes it: the human for one to the human (whoever types), else its addressee."""
    events = core.events()
    question = bus.find(ask_id, events)
    if question.get("kind") != "ask":
        raise HQError(f"{ask_id} is not a question. `hq asks` lists the open ones.")
    if ask_id not in {a["seq"] for a in state.open_asks(events)}:
        raise HQError(f"question {ask_id} is already answered.")
    me = addr.whoami()
    to = question.get("to", addr.HUMAN)
    if to != addr.HUMAN and to != me.address:
        raise HQError(f"question {ask_id} was for {to}, and you are {me.address}.")
    return question, addr.HUMAN if to == addr.HUMAN else me.address


def _close(question: dict, sender: str, title: str, body: str, how: dict) -> tuple[dict, list[str]]:
    record = {"kind": "message", "from": sender, "to": question["from"], "title": title, "body": body, **how}
    if question.get("orch"):
        record["orch"] = question["orch"]
    written = core.append(record)
    core.append({"kind": "ask.closed", "from": sender, "ref": question["seq"], **how})
    return written, doorbell.ring(question["from"], sender, written["seq"])


def answer(ask_id: int, text: str) -> tuple[dict, list[str]]:
    """Answer an open question. It reaches the asker and wakes it."""
    question, sender = _open_question(ask_id)
    return _close(question, sender, f"Answer: {question['question'][:60]}", text, {"answers": ask_id})


def dismiss(ask_id: int, note: str = "") -> tuple[dict, list[str]]:
    """Close a question without answering it. The asker is told, and woken, to go on without an answer."""
    question, sender = _open_question(ask_id)
    who = addr.NAME if sender == addr.HUMAN else sender
    body = (f"{who} dismissed your question {ask_id} without answering it" + (f": {note.strip()}" if note.strip() else ".")
            + " Go on with your own judgment. Ask again only if you truly cannot go on without an answer.")
    return _close(question, sender, f"Dismissed: {question['question'][:60]}", body, {"dismisses": ask_id})


def pause(reason: str, on: str | None) -> orch_mod.Orch:
    if not reason.strip():
        raise HQError(f"say why: hq pause \"waiting on {addr.NAME}'s answer to question 412\"")
    me = addr.whoami()
    o = orch_mod.require(me)
    core.append({"kind": "pause", "orch": o.id, "from": me.address, "reason": reason.strip(),
                 "on": addr.validate(on) if on else None})
    outcomes.sample(o.members[me.address], "paused")
    awake.release(me.address, "paused")
    return o


def verify(address: str, verdict: str) -> None:
    """Record the lead's own check of a worker's delivered output, separate from the worker's result."""
    me = addr.whoami()
    if verdict not in outcomes.VERDICTS:
        raise HQError("Choose a listed verification result.")

    def check(events):
        o = orch_mod.require(me, events)
        if me.address != o.lead or address == o.lead:
            raise HQError("Only the lead can verify a worker.")
        m = o.members.get(address)
        if not m or not m.done:
            raise HQError("Verify a worker in this orchestration after it stands down.")
        if (o.id, m.attempt, m.session) != expected:
            raise HQError("The worker changed. Check the current work before verifying it.")

    o = orch_mod.require(me)
    m = o.members.get(address)
    expected = (o.id, m.attempt if m else None, m.session if m else None)
    core.append({"kind": "worker.verification", "orch": o.id, "from": me.address, "address": address,
                 "attempt": expected[1], "verdict": verdict}, check=check)


def done(summary: str, force: bool = False, result: str = "unverified") -> tuple[orch_mod.Orch, bool, str | None]:
    """Stand down. The lead's done ends the orchestration at 100%, once every member is done. Returns the
    orchestration, whether it ended, and what the agent is told about cleaning up its worktree."""
    me = addr.whoami()
    o = orch_mod.require(me)
    ending = me.address == o.lead
    if ending:
        open_members = [m.address for m in o.members.values() if m.address != me.address and not m.done]
        if open_members and not force:
            raise HQError(f"still working: {', '.join(open_members)}. The lead stands down last; "
                          "pass --force to end the orchestration anyway.")
    o, tidy, _ = stand_down(o.id, me.address, me.address, summary, result)
    return o, ending, tidy


def stand_down(oid: str, address: str, by: str, summary: str,
               result: str = "unverified") -> tuple[orch_mod.Orch, str | None, list[str]]:
    """A member is done, by its own `done` or the person's Done in the cockpit: one function for both. The member
    cleans up after itself: it is told what its worktree still holds that nothing else has (the agent in what
    its done returns; one the person marked done is rung with it). hq removes the worktree only once nothing
    in it would be lost (launch.sweep_worktrees), never under work in flight. A lead's own done ends the
    orchestration, and any member still on is rung the same way. Returns the orchestration, the cleanup note
    and what was rung."""
    from . import launch
    o = orch_mod.get(oid)
    m = o.members[address]
    core.append({"kind": "done", "orch": o.id, "from": by, "summary": summary,
                 **({} if by == address else {"for": address})})
    outcomes.sample(m, "done", result)
    awake.release(address, "done")
    notes = []
    if address == o.lead and by == address:
        core.append({"kind": "progress", "orch": o.id, "from": address, "pct": 100, "note": summary})
        core.append({"kind": "orch.end", "orch": o.id, "from": address, "summary": summary})
        notes = _nudge_open(orch_mod.get(o.id), by)
    try:
        review.fire(o.id, address)         # what it shipped gets reviewed; the done stands either way
    except (HQError, OSError):
        pass
    tidy = launch.cleanup(m.cwd)
    if tidy and by != address and m.session:
        notes.append(_nudge(o, m, by, tidy, f"marked you ({m.address}) done in"))
    return orch_mod.get(o.id), tidy, notes


def end(summary: str, oid: str | None = None, by: str | None = None) -> tuple[orch_mod.Orch, list[str]]:
    """End an orchestration (the lead's `hq orch end`, the person's Done on it). Members still on are not stood
    down (a reopen brings them back as they were), but each is rung to clean up its worktree, as a member marked
    done is."""
    o = orch_mod.end(summary, oid, by)
    return o, _nudge_open(o, by or addr.whoami().address)


def _nudge_open(o: orch_mod.Orch, by: str) -> list[str]:
    """Ring each member of an ended orchestration that never stood down and whose worktree holds work nothing
    else has."""
    from . import launch
    notes = []
    for m in o.members.values():
        if not m.done:
            outcomes.sample(m, "ended", "incomplete")
        tidy = None if m.done or not m.session or m.address == by else launch.cleanup(m.cwd)
        if tidy:
            notes.append(_nudge(o, m, by, tidy, "ended the orchestration you are in,"))
    return notes


def _nudge(o: orch_mod.Orch, m: orch_mod.Member, by: str, tidy: str, what: str) -> str:
    """Ring a member whose part someone else ended with what to clean up. Stood down or in an ended orchestration,
    ordinary mail no longer wakes it: the notice goes to its session directly, once, and is kept as a message."""
    who = addr.NAME if by == addr.HUMAN else by
    rec = core.append({"kind": "message", "orch": o.id, "from": addr.HQ, "to": m.address,
                       "title": "Clean up your worktree", "body": f"{who} {what} \"{o.title}\". {tidy}"})
    how = doorbell.ring_session(m.harness or harness.default(), m.session, m.cwd,
                                f"hq: {who} {what} \"{o.title}\" ({o.id}). {tidy} Then end your turn; you need not "
                                f"run `done` (message {rec['seq']}).")
    return (f"told {m.address} to clean up its worktree ({how} session {m.session[:8]})" if how else
            f"{m.address}'s worktree holds unsaved work; its session could not be rung now (message {rec['seq']})")


def _member(address: str, oid: str | None, by: str | None, verb: str):
    """The member a lead or the person acts on, checked: (snapshot, orchestration, member, by)."""
    snap = state.snapshot()
    if oid:
        o = snap.orchs.get(oid)
        if o is None:
            raise HQError(f"no orchestration {oid!r}.")
    else:
        o = next((x for x in snap.orchs.values() if x.active and address in x.members), None)
        if o is None:
            raise HQError(f"{address} is not a member of an active orchestration. `hq orchs` lists them.")
    if not o.active:
        raise HQError(f"{o.id} has ended.")
    m = o.members.get(address)
    if m is None:
        raise HQError(f"{address} is not in {o.id}.")
    by = by or addr.whoami().address
    if by not in (addr.HUMAN, o.lead):
        raise HQError(f"only the lead ({o.lead}) or {addr.NAME} {verb} a member; you are {by}.")
    if address == o.lead:
        raise HQError(f"{address} leads {o.id}: end the orchestration instead (`hq orch end`).")
    return snap, o, m, by


def _halt(snap, m) -> list[str]:
    """Stop a member's session through its harness; one open in a Terminal tab is left to the person."""
    live = snap.session(m.session)
    if live is not None and live.kind != "background":
        return [f"{m.address} is open in a {live.kind} session ({live.handle}); its window stays open until "
                "someone types /exit there"]
    if live is not None:
        harness.adapter(live.harness).stop(live)
        return [f"stopped {m.address}'s session {live.session[:8]}"]
    return []


def stop_member(address: str, oid: str | None = None, by: str | None = None, summary: str = "") -> list[str]:
    """Halt a member and keep it halted: its session is stopped through its harness (a killed process is
    brought back by Claude Code's own daemon; a stop is not) and it is recorded as stood down, so no
    message, `hq wake` or timed wake resumes it (`hq resume <session>` reopens it by hand). The lead does
    this from the CLI, the person from the cockpit (by=human)."""
    snap, o, m, by = _member(address, oid, by, "stops")
    notes = _halt(snap, m)
    if not m.done:
        core.append({"kind": "done", "orch": o.id, "from": by, "for": address,
                     "summary": summary.strip() or f"stopped by {addr.NAME if by == addr.HUMAN else by}"})
        outcomes.sample(m, "stopped", "incomplete")
    awake.release(address, "stopped")
    notes.append(f"{address} is stood down: no message or wake resumes it"
                 + (f" (`hq resume {m.session[:8]}` reopens its session by hand)" if m.session else ""))
    return notes


def remove_member(address: str, oid: str | None = None, by: str | None = None, summary: str = "") -> list[str]:
    """Take a member out of an orchestration: its session is stopped as `stop_member` stops it, and it leaves
    the member list, so it no longer counts on the gauge, gets @orch mail or shows a card, and its session no
    longer holds the address (it may be added again). The timeline keeps what it did. The lead or the person."""
    snap, o, m, by = _member(address, oid, by, "removes")
    notes = _halt(snap, m)
    core.append({"kind": "orch.remove", "orch": o.id, "from": by, "address": address,
                 "summary": summary.strip() or f"removed by {addr.NAME if by == addr.HUMAN else by}"})
    if not m.done:
        outcomes.sample(m, "removed", "incomplete")
    awake.release(address, "removed")
    if m.session:
        addr.unbind_session(m.session, address)
    return notes + [f"removed {address} from {o.id}"]


def message_leads(body: str, by: str, title: str = "") -> tuple[list[str], list[str]]:
    """Send one message to the lead of every active orchestration that has not stood down, each the ordinary way
    (its inbox, then its ring), so replies and read marks work as for any message. Returns (leads, notes)."""
    if not body.strip():
        raise HQError("say what to send to every lead.")
    title = title.strip() or f"From {addr.NAME if by == addr.HUMAN else by}, to every lead"
    sent, notes = [], []
    for o in orch_mod.fold(core.events()).values():
        lead = o.members.get(o.lead)
        if not o.active or lead is None or lead.done or o.lead == by:
            continue
        written = core.append({"kind": "message", "from": by, "to": o.lead, "orch": o.id, "title": title,
                               "body": body.strip()})
        sent.append(o.lead)
        notes += doorbell.ring(o.lead, by, written["seq"])
    if not sent:
        notes.append("no orchestration has a lead still working: nothing was sent")
    return sent, notes


def closeout(oid: str, by: str) -> list[str]:
    """Close out a finished orchestration: stop and remove its members' background sessions (Claude
    Code removes each worktree when that is safe). Sessions a person has open in Terminal are left."""
    snap = state.snapshot()
    o = snap.orchs.get(oid)
    if o is None:
        raise HQError(f"no orchestration {oid!r}.")
    if o.active:
        raise HQError(f"{oid} is still running; it closes out once its lead stands down.")
    notes = []
    for m in o.members.values():
        live = snap.session(m.session)
        if live is not None and live.kind != "background":
            notes.append(f"left {m.address}: open in {live.kind} session {live.handle}")
            continue
        if not m.session:
            continue
        adapter = harness.adapter(m.harness)
        try:
            gone = live or harness.Session(m.harness or harness.default(), m.session, m.session[:8], m.cwd or "",
                                           "", "background", "")
            if live is not None:
                adapter.stop(live)
            adapter.remove(gone)
            notes.append(f"removed {m.address}'s session {m.session[:8]}")
        except HQError as exc:
            notes.append(f"could not remove {m.address}'s session: {exc}")
    core.append({"kind": "orch.closed", "orch": oid, "from": by})
    return notes


def wake(target: str) -> list[str]:
    """Resume every stopped or paused member of an orchestration, or one member by address."""
    me = addr.whoami()
    snap = state.snapshot()
    if target in snap.orchs:
        o = snap.orchs[target]
        pairs = [(o, m) for m in o.members.values()]
    else:
        pairs = [(o, o.members[target]) for o in snap.orchs.values() if o.active and target in o.members]
        if not pairs:
            raise HQError(f"{target!r} is neither an orchestration id nor a member of an active one.")
    if not pairs[0][0].active:
        raise HQError(f"{target} has ended.")
    notes = doorbell.wake(snap, pairs, me.address,
                          f"hq: {me.address} woke you as {{address}}. Read your mail with hq's `msg_read` "
                          f"tool (the CLI: `hq msg read`), then carry on with your part. {core.REPORT}")
    return notes or ["nobody to wake: every member is running or stood down"]
