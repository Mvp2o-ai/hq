"""Stalled orchestrations: a quiet one's lead is reminded to have its members end their turns properly.

Agents often just stop: a turn ends idle, with no `ask` and no status, and the person cannot see that
anything waits on them. Once a minute (the cockpit's refresh) hq looks at its own state, with no model and
no reading of prose, for an orchestration that is stalled:

- active, not queued for the person's Start, its lead a member that has not stood down;
- not waiting on the person: no open question to them from it, no member paused on them;
- no member at work: every session idle or gone, as its harness says (the normalized Session state, so
  any harness); a member whose harness could not be listed may be at work, so it is never pinged;
- nothing in its log for `stall.quiet` (config.toml, default 15m).

Its lead alone is handed a fixed reminder, through the same ring as mail (doorbell.wake), and the ping is
recorded as a `stall` event: once per stall, then nothing until the orchestration shows new activity and goes
quiet again. The ping and the wake it causes are not activity. Members are never pinged.

A lead the ring cannot reach would sit there unseen: one in a session its harness does not ring (Claude Code's
open Terminal tab), or one whose launch never gave it a session. Then the person is asked instead, on the
lead's behalf (marked `auto`), so the orchestration shows as needing them; the open ask keeps it from being
pinged again, and answering it reaches the lead like any answer.

Cheap when nothing is stalled: the log alone rules an orchestration out; the harness's session list is asked
only for one the log says is quiet.
"""
from __future__ import annotations

from . import address as addr
from . import config, core, doorbell, harness, state
from . import orch as orch_mod
from .core import HQError

SENDER = "hq/stall"
PROMPT = ("hq: your orchestration has been quiet for {quiet}, and nothing in it is working or waiting on "
          f"{addr.NAME}. As its lead ({{address}}), make sure every member has ended its turn properly: a "
          f"current `status`, and an `ask` if it needs {addr.NAME}. Stand down members that are finished "
          "(`done`), and end with `status` and `ask` (or `pause`) yourself. This reminder comes once per stall.")
UNREACHABLE = ("{title} has been quiet for {quiet}: nothing in it is working or waiting on you, and hq could not "
               "wake its lead, {lead}: {why}. {fix}")


def quiet_for() -> float:
    return core.parse_duration(str(config.get("stall.quiet")))


def _activity(events: list[dict], o: orch_mod.Orch) -> tuple[int, float]:
    """(seq, ts) of the orchestration's latest activity, and whether it was pinged since: its own events and
    mail to or from its members, leaving out the ping and the wake it caused."""
    seq, ts = 0, o.started
    to_orch = f"@{o.id}"
    for e in events:
        if e.get("kind") == "stall" or (e.get("kind") == "wake" and e.get("from") == SENDER):
            continue
        if (e.get("orch") == o.id or e.get("from") in o.members or e.get("to") in o.members
                or e.get("to") == to_orch):
            seq, ts = e["seq"], core.parse_iso(e["ts"])
    return seq, ts


def _pinged_since(events: list[dict], oid: str, seq: int) -> bool:
    return any(e.get("kind") == "stall" and e.get("orch") == oid and e["seq"] > seq for e in events)


def _quiet(events: list[dict], at: float) -> list[tuple[orch_mod.Orch, int, float]]:
    """From the log alone: orchestrations that are quiet, not waiting on the person and not yet pinged."""
    asks = state.open_asks(events)
    out = []
    for o in orch_mod.fold(events).values():
        lead = o.members.get(o.lead)
        if not o.active or o.queued or lead is None or lead.done:
            continue
        if any(a.get("to", addr.HUMAN) == addr.HUMAN and (a.get("orch") == o.id or a["from"] in o.members)
               for a in asks):
            continue
        if any(m.paused and m.paused.get("on") == addr.HUMAN for m in o.members.values() if not m.done):
            continue
        seq, ts = _activity(events, o)
        if at - ts < quiet_for() or _pinged_since(events, o.id, seq):
            continue
        out.append((o, seq, ts))
    return out


def _at_rest(snap: state.Snapshot, o: orch_mod.Orch) -> bool:
    """No member at work or waiting on the person, by its harness's normalized state."""
    for m in o.members.values():
        live = snap.session(m.session)
        if live is None:
            # Not listed: gone, unless its harness could not be asked; unknown counts as at work.
            if not m.done and (m.harness or harness.default()) in snap.errors:
                return False
            continue
        # At rest only when its harness says so: its normalized state is idle (harness.STATE_WORDS) and its
        # process is idle or not running. A word hq does not know counts as at work. process is None when the
        # harness does not say what its process does: the state decides alone. Blocked needs the person (the
        # hanging sweep files its ask). A member that stood down only has to not be working.
        if live.state == "working" or live.process not in (None, "", "idle"):
            return False
        if not m.done and live.state != "idle":
            return False
    return True


def ping(events: list[dict] | None = None) -> list[str]:
    """Ping the lead of each stalled orchestration; return what was done."""
    events = core.events() if events is None else events
    at = core.now()
    quiet = _quiet(events, at)
    if not quiet:
        return []
    snap = state.snapshot(events)
    notes = []
    for o, seq, ts in quiet:
        if not _at_rest(snap, o):
            continue
        lead = o.members[o.lead]
        live = snap.session(lead.session)
        try:
            adapter = harness.adapter(lead.harness)
        except HQError:
            continue
        if live is not None and adapter.restarts(live) and not doorbell.quiet(live):
            continue                         # a ring would restart it under someone at work: next minute

        def once(log: list[dict], oid: str = o.id, seq: int = seq) -> None:
            if _pinged_since(log, oid, seq):
                raise HQError("already pinged")
        try:
            pinged = core.append({"kind": "stall", "orch": o.id, "from": SENDER, "to": o.lead,
                                  "note": f"quiet {core.fmt_duration(at - ts)}: reminded the lead"}, once)
        except HQError:
            continue
        text = PROMPT.format(quiet=core.fmt_duration(at - ts), address="{address}")
        rang = doorbell.wake(snap, [(o, lead)], SENDER, text)
        notes += [f"{o.id} stalled: " + n for n in rang]
        if not _woken(o.lead, pinged["seq"]):
            notes.append(f"{o.id} stalled: " + _ask(o, lead, live, at - ts, rang, pinged["seq"]))
    return notes


def _woken(lead: str, since: int) -> bool:
    return any(e.get("kind") == "wake" and e.get("from") == SENDER and e.get("to") == lead and e["seq"] > since
               for e in core.events())


def _ask(o: orch_mod.Orch, lead: orch_mod.Member, live, quiet: float, rang: list[str], seq: int) -> str:
    """Ask the person to reach a lead the ring could not: the orchestration would otherwise wait unseen."""
    if not lead.session:
        why, fix = ("it has no session (its launch did not finish)",
                    "Remove it and launch it again, or end the orchestration.")
    elif live is not None and live.kind == "interactive":
        why = f"it runs in an open {live.kind} session ({lead.session[:8]}), which hq never rings"
        fix = (f"Type in that session to carry on, or move it to the cockpit (`hq bring {lead.session[:8]}`, "
               "then /exit there), where mail wakes it.")
    else:
        why = "; ".join(r.removeprefix(f"{lead.address} ") for r in rang) or "its harness did not take the ring"
        fix = "Open its session, or end the orchestration."
    question = UNREACHABLE.format(title=o.title, quiet=core.fmt_duration(quiet), lead=lead.address, why=why, fix=fix)
    core.append({"kind": "ask", "from": lead.address, "to": addr.HUMAN, "orch": o.id, "question": question,
                 "choices": [], "blocking": False, "auto": f"stall:{seq}"})
    return f"asked {addr.NAME} to reach {lead.address}: {why}"
