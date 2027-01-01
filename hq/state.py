"""The one state function: the log joined with the live session list.

The cockpit, `hq orchs` in a terminal and any agent read this, so they cannot disagree.
Member states match the cockpit: working, blocked (needs you), idle, paused, done (stood down),
stopped, unknown (the harness could not be asked).
"""
from __future__ import annotations

from dataclasses import dataclass

from . import awake, core, harness
from . import orch as orchs_mod
from .address import HUMAN

LABELS = {"working": "Working", "blocked": "Needs you", "idle": "Idle", "paused": "Paused",
          "done": "Stood down", "stopped": "Stopped", "unknown": "Unknown"}


@dataclass
class Snapshot:
    events: list[dict]
    orchs: dict[str, orchs_mod.Orch]
    sessions: list[harness.Session]
    errors: dict[str, str]     # harness -> why its sessions could not be listed
    asks: list[dict]

    def session(self, session_id: str | None) -> harness.Session | None:
        return next((s for s in self.sessions if s.session == session_id), None) if session_id else None


def open_asks(events: list[dict]) -> list[dict]:
    closed = {e["ref"] for e in events if e.get("kind") == "ask.closed"}
    return [e for e in events if e.get("kind") == "ask" and e["seq"] not in closed]


def snapshot(events: list[dict] | None = None) -> Snapshot:
    events = core.events() if events is None else events
    sessions, errors = harness.all_sessions()
    return Snapshot(events, orchs_mod.fold(events), sessions, errors, open_asks(events))


def member_state(snap: Snapshot, m: orchs_mod.Member) -> str:
    """A session that is working is working, whatever the member said about itself (stood down,
    paused, asked the person): those are bookkeeping, the harness is what is happening now."""
    live = snap.session(m.session)
    if live and live.state == "working":
        return "working"
    if m.done:
        return "done"
    if m.paused:
        return "paused"
    if any(a["from"] == m.address and a.get("blocking") for a in snap.asks):
        return "blocked"
    if live:
        return live.state
    return "unknown" if (m.harness or harness.default()) in snap.errors else "stopped"


def health(snap: Snapshot, o: orchs_mod.Orch) -> str:
    if not o.active:
        return "finished"
    if o.queued:
        return "received"
    states = [member_state(snap, m) for m in o.members.values()]
    if "blocked" in states or any(a.get("orch") == o.id and a.get("blocking") for a in snap.asks):
        return "needs you"
    still_on = [s for s in states if s != "done"]
    if still_on and all(s == "paused" for s in still_on):
        return "paused"
    if "stopped" in still_on:
        return "stalled"
    return "active"


def orch_json(snap: Snapshot, o: orchs_mod.Orch, at: float) -> dict:
    return {
        "id": o.id, "title": o.title, "description": o.description, "accent": o.accent,
        "lead": o.lead, "max_wait": o.max_wait, "health": health(snap, o),
        "progress": o.progress, "note": o.progress_note, "note_from": o.progress_from,
        "history": [{"ts": core.iso(t), "pct": p} for t, p in o.history],
        "quiet_seconds": max(0, int(at - o.last_ts)), "started": core.iso(o.started),
        "ended": ({**o.ended, "ts": core.iso(o.ended["ts"])} if o.ended else None),
        "members": [{
            "address": m.address, "project": m.project, "role": m.role, "harness": m.harness, "model": m.model,
            "verification": m.verification,
            "session": m.session, "cwd": m.cwd, "state": member_state(snap, m),
            "status": m.status, "progress": m.progress, "progress_note": m.progress_note,
            "paused": ({**m.paused, "ts": core.iso(m.paused["ts"])} if m.paused else None),
            "done": ({**m.done, "ts": core.iso(m.done["ts"])} if m.done else None),
            "quiet_seconds": max(0, int(at - m.last_ts)) if m.last_ts else None,
        } for m in o.members.values()],
        "asks": [ask_json(a) for a in snap.asks if a.get("orch") == o.id],
        "received": o.received, "go": ({**o.go, "ts": core.iso(o.go["ts"])} if o.go else None),
        "intake": _intake(snap, o),
    }


def _intake(snap: Snapshot, o: orchs_mod.Orch) -> dict | None:
    if not o.intake:
        return None
    from . import intake                 # intake builds on state; imported here to keep the cycle out
    known = intake.index(snap.events).get(o.intake)
    return {"key": o.intake, **(known["summary"] if known else {})}


def closed_sessions(events: list[dict]) -> dict[str, dict]:
    """session id -> the session.hidden event, for loose sessions the person closed and has not reopened."""
    out: dict[str, dict] = {}
    for e in events:
        if e.get("kind") == "session.hidden":
            out[e["session"]] = e
        elif e.get("kind") == "session.shown":
            out.pop(e["session"], None)
    return out


def ask_json(a: dict) -> dict:
    return {"id": a["seq"], "from": a["from"], "to": a.get("to", HUMAN), "orch": a.get("orch"),
            "question": a["question"], "choices": a.get("choices") or [],
            "blocking": bool(a.get("blocking")), "ts": a["ts"], "auto": bool(a.get("auto"))}


def new_for_human(events: list[dict], since: int, blocking_only: bool = False) -> list[dict]:
    """What started waiting on the human after seq `since` and still waits: a question to them that
    is still open, or a member that paused on them and has not moved since."""
    asks = {a["seq"] for a in open_asks(events)}
    paused = {(o.id, m.address): m.paused["seq"] for o in orchs_mod.fold(events).values() if o.active
              for m in o.members.values() if m.paused and m.paused.get("seq")}
    out = []
    for e in events:
        if e["seq"] <= since:
            continue
        if (e.get("kind") == "ask" and e.get("to", HUMAN) == HUMAN and e["seq"] in asks
                and (e.get("blocking") or not blocking_only)):
            out.append({"type": "ask", **ask_json(e)})
        elif (e.get("kind") == "pause" and e.get("on") == HUMAN
              and paused.get((e.get("orch"), e["from"])) == e["seq"]):
            out.append({"type": "pause", "id": e["seq"], "from": e["from"], "orch": e.get("orch"),
                        "reason": e["reason"], "ts": e["ts"]})
    return out


def state(include_finished: bool = False, snap: Snapshot | None = None) -> dict:
    snap = snapshot() if snap is None else snap
    at = core.now()
    members = {m.session for o in snap.orchs.values() if o.active for m in o.members.values()}
    closed = closed_sessions(snap.events)
    return {
        "at": core.iso(at),
        "orchestrations": [orch_json(snap, o, at) for o in
                           sorted((o for o in snap.orchs.values() if o.active), key=lambda o: -o.started)],
        "finished": [{"id": o.id, "title": o.title, "accent": o.accent, "ended": core.iso(o.ended["ts"]),
                      "summary": o.ended.get("summary"), "members": list(o.members)}
                     for o in snap.orchs.values() if include_finished and not o.active and not o.closed],
        "sessions": [{**s.to_json(), "prompt": harness.first_prompt(s)} for s in snap.sessions
                     if s.session not in members and s.session not in closed],
        "closed": [{"session": sid, "name": e.get("name"), "cwd": e.get("cwd"), "harness": e.get("harness"),
                    "ts": e["ts"]} for sid, e in closed.items()],
        "asks": [ask_json(a) for a in snap.asks],
        "awake": awake.status(),
        "errors": [f"{h}: {e}" for h, e in snap.errors.items()],
    }
