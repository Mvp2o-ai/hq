"""Orchestrations: a titled group of agents with one gauge, folded from the event log.

Each member reports its own progress; the orchestration's gauge is their average, the lead included
(a member that has not reported counts 0, one that is done counts 100)."""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field

from . import address as addr
from . import core, models
from . import harness as harness_mod
from .core import HQError

# Kept apart from red, amber and green, which mean something on the gauge. Same order as the
# wireframe (design/cockpit.html).
ACCENTS = ["#5cc8ff", "#c59bff", "#ff8fd0", "#f2efe6"]
DEFAULT_MAX_WAIT = 3600.0


@dataclass
class Member:
    address: str
    role: str
    harness: str | None = None
    session: str | None = None
    cwd: str | None = None
    status: str | None = None          # the one line on its card
    progress: int | None = None
    progress_note: str | None = None
    paused: dict | None = None         # {"reason", "on", "ts", "seq"} while paused
    done: dict | None = None           # {"summary", "ts"} once stood down
    base: str | None = None            # the commit it joined on: what it shipped is base..its head (hq/review.py)
    permission_mode: str | None = None
    model: str | None = None
    attempt: int | None = None
    verification: str | None = None
    last_ts: float = 0.0

    @property
    def project(self) -> str:
        return addr.split(self.address)[0]


@dataclass
class Orch:
    id: str
    title: str
    description: str
    accent: str
    lead: str
    max_wait: float
    started: float
    members: dict[str, Member] = field(default_factory=dict)
    progress: int = 0
    progress_note: str | None = None   # the latest progress note, from whichever member
    progress_from: str | None = None
    history: list[tuple[float, int]] = field(default_factory=list)
    ended: dict | None = None
    received: bool = False             # came in through intake: agents plan, nothing is built until Start
    go: dict | None = None             # {"by", "ts"} once the person pressed Start on a received one
    intake: str | None = None          # the source:ref it came from
    closed: bool = False               # a finished orchestration the person closed out
    last_ts: float = 0.0

    @property
    def active(self) -> bool:
        return self.ended is None

    @property
    def queued(self) -> bool:
        """Received and waiting for the person's Start."""
        return self.received and self.go is None and self.active

    def gauge(self) -> int:
        if self.ended is not None:
            return 100
        pcts = [100 if m.done else (m.progress or 0) for m in self.members.values()]
        return round(sum(pcts) / len(pcts)) if pcts else 0


def fold(events: list[dict]) -> dict[str, Orch]:
    orchs: dict[str, Orch] = {}
    for e in events:
        kind, oid = e.get("kind"), e.get("orch")
        ts = core.parse_iso(e["ts"])
        if kind == "orch.start":
            orchs[oid] = Orch(oid, e["title"], e.get("description", ""), e["accent"], e["lead"],
                              e.get("max_wait", DEFAULT_MAX_WAIT), ts, last_ts=ts,
                              received=bool(e.get("received")), intake=e.get("intake"))
            continue
        o = orchs.get(oid)
        if o is None:
            continue
        o.last_ts = max(o.last_ts, ts)
        sender = o.members.get(e.get("from", ""))
        if sender is not None:
            sender.last_ts = max(sender.last_ts, ts)
        if kind == "orch.member":
            m = o.members.get(e["address"]) or Member(e["address"], e.get("role", "member"))
            if e.get("session") and e["session"] != m.session:
                m.permission_mode = e.get("permission_mode")
                m.model = e.get("model")
                m.attempt = e.get("attempt")
                m.verification = None
            for key in ("role", "harness", "session", "cwd"):
                if e.get(key):
                    setattr(m, key, e[key])
            m.base = m.base or e.get("base")   # the first one: a later session of the same member keeps it
            m.last_ts = max(m.last_ts, ts)
            o.members[m.address] = m
        elif kind == "worker.verification" and e.get("from") == o.lead:
            target = o.members.get(e["address"])
            if target and target.done and target.attempt == e.get("attempt"):
                target.verification = e["verdict"]
        elif kind == "orch.remove":
            o.members.pop(e["address"], None)
        elif kind == "orch.end":
            o.ended = {"summary": e.get("summary", ""), "ts": ts, "by": e.get("from")}
        elif kind == "orch.reopen":
            o.ended = None
        elif kind == "orch.go":
            o.go = {"by": e.get("from"), "ts": ts}
        elif kind == "orch.closed":
            o.closed = True
        elif kind == "progress":
            if sender is not None:
                sender.progress, sender.progress_note = int(e["pct"]), e.get("note")
                o.progress_note, o.progress_from = e.get("note"), sender.address
        elif kind == "status" and sender is not None:
            sender.status = e["note"]
        elif kind == "pause" and sender is not None:
            sender.paused = {"reason": e["reason"], "on": e.get("on"), "ts": ts, "seq": e.get("seq")}
        elif kind == "wake":
            target = o.members.get(e.get("to", ""))
            if target is not None:
                target.paused = None
        elif kind == "done":
            # An agent stands itself down; the person or the lead may stand a member down (`for`).
            target = o.members.get(e["for"]) if e.get("for") and e.get("from") in (addr.HUMAN, o.lead) else sender
            if target is not None:
                target.done = {"summary": e.get("summary", ""), "ts": ts, "by": e.get("from")}
                target.paused = None
        if kind in ("orch.member", "orch.remove", "orch.end", "orch.reopen", "progress", "done"):
            pct = o.gauge()
            if pct != o.progress:
                o.progress = pct
                o.history.append((ts, pct))
    return orchs


def get(oid: str, events: list[dict] | None = None) -> Orch:
    orchs = fold(core.events() if events is None else events)
    if oid not in orchs:
        raise HQError(f"no orchestration {oid!r}. `hq orchs --all` lists them.")
    return orchs[oid]


def of(me: addr.Identity, events: list[dict] | None = None) -> Orch | None:
    """The active orchestration the agent is a member of, if any (its task is the orchestration id)."""
    orchs = fold(core.events() if events is None else events)
    for o in orchs.values():
        if o.active and me.address in o.members:
            return o
    return None


def require(me: addr.Identity, events: list[dict] | None = None) -> Orch:
    o = of(me, events)
    if o is None:
        raise HQError(
            f"{me.address} is not in an active orchestration. Start one with "
            "`hq orch start --title … --description …` (one agent is a valid orchestration).")
    return o


def groups(events: list[dict]) -> dict[str, set[str]]:
    """orchestration id -> member addresses, for delivering @orch messages."""
    return {oid: set(o.members) for oid, o in fold(events).items()}


def member_address(project: str, oid: str, name: str | None = None) -> str:
    """The one place a member's address is made: project/<oid>, or project/<oid>.<name> for a second agent
    from the same project. Agents never type an address; they give at most the short name."""
    addr.validate(project)
    if not name:
        return f"{project}/{oid}"
    if "/" in name or "." in name or name.startswith(oid):
        raise HQError(f"{name!r} looks like an address. Give only the short name (for example --name review); "
                      f"hq makes {project}/{oid}.<name>.")
    short = addr.slug(name, 24)
    return f"{project}/{oid}.{short}"


def check_free(addresses: list[str], sessions: list[str | None], oid: str | None = None,
               orchs: dict[str, "Orch"] | None = None) -> None:
    """Refuse an address, or a session, that already belongs to another active orchestration: one agent is in
    one place, and a clash would send mail and wakes to the wrong one."""
    orchs = fold(core.events()) if orchs is None else orchs
    for o in orchs.values():
        if not o.active or o.id == oid:
            continue
        for a in addresses:
            if a in o.members:
                raise HQError(f"{a} is already in the active orchestration {o.id} ({o.title}).")
        for m in o.members.values():
            if m.session and m.session in sessions:
                raise HQError(f"session {m.session[:8]} is already {m.address} in the active orchestration "
                              f"{o.id} ({o.title}). End that one first, or leave it out.")


def _member_event(oid: str, sender: str, address: str, role: str, harness: str | None,
                  session: str | None, cwd: str | None, base: str | None = None) -> dict:
    return {"kind": "orch.member", "orch": oid, "from": sender, "address": address, "role": role,
            "harness": harness, "session": session, "cwd": cwd, **({"base": base} if base else {})}


def _new_id(title: str, existing: dict[str, Orch]) -> str:
    while True:
        oid = f"{addr.slug(title, 24)}-{secrets.token_hex(2)}"
        if oid not in existing:
            return oid


def _open(title: str, description: str, max_wait: float, sender: str,
          lead_project: str, **extra) -> str:
    """Write orch.start and return the new id. The lead is lead_project/<id>."""
    if not title.strip() or not description.strip():
        raise HQError("an orchestration needs a title and a description.")
    existing = fold(core.events())
    oid = _new_id(title, existing)
    core.append({"kind": "orch.start", "orch": oid, "from": sender or f"{lead_project}/{oid}",
                 "title": title.strip(), "description": description.strip(),
                 "accent": ACCENTS[len(existing) % len(ACCENTS)], "lead": member_address(lead_project, oid),
                 "max_wait": max_wait, **extra})
    return oid


def start(title: str, description: str, max_wait: float = DEFAULT_MAX_WAIT) -> Orch:
    """Start an orchestration led by the caller, and bind the caller to it."""
    me = addr.whoami()
    if me.source == "env":
        raise HQError(f"you are {me.address} (fixed at launch); only an agent you can rebind may lead.")
    models.check_lead(me.harness, models.stored(me.harness, me.session))
    check_free([], [me.session])
    oid = _open(title, description, max_wait, "", me.project)
    lead = member_address(me.project, oid)
    core.append(_member_event(oid, lead, lead, "lead", me.harness, me.session, me.cwd, _head(me.cwd)))
    addr.bind(oid)
    return get(oid)


def add(project: str, role: str = "member", oid: str | None = None, harness: str | None = None,
        session: str | None = None, cwd: str | None = None, name: str | None = None,
        by: str | None = None) -> tuple[Orch, Member]:
    """Record a member. Launching is separate (harness.launch_member)."""
    me = addr.whoami()
    events = core.events()
    o = get(oid, events) if oid else require(me, events)
    if not o.active:
        raise HQError(f"{o.id} has ended.")
    address = member_address(project, o.id, name)
    if address in o.members:
        raise HQError(f"{address} is already in {o.id}. Give a second {project} agent a short name "
                      f"with --name (for example --name review).")
    check_free([address], [session], o.id, fold(events))
    harness = harness or harness_mod.default()
    core.append(_member_event(o.id, by or me.address, address, role, harness, session,
                              os.path.realpath(cwd) if cwd else None))
    if session:
        addr.bind_session(session, address)
    o = get(o.id)
    return o, o.members[address]


def set_session(o: Orch, address: str, session: str, harness: str, cwd: str | None = None,
                base: str | None = None, permission_mode: str | None = None,
                model: str | None = None, attempt: int | None = None) -> None:
    """Record the session a member runs in, the folder it really runs in (its worktree), and the commit it
    started from."""
    m = o.members[address]
    event = _member_event(o.id, addr.whoami().address, address, m.role, harness, session, cwd or m.cwd, base)
    if attempt:
        event.update(model=model, attempt=attempt)
    if permission_mode:
        event["permission_mode"] = permission_mode
    core.append(event)
    addr.bind_session(session, address)


def adopt(title: str, description: str, members: list[dict], max_wait: float = DEFAULT_MAX_WAIT,
          by: str | None = None) -> Orch:
    """Record sessions that already exist as one orchestration. Nothing is launched.

    members: [{"project", "session", "role", "harness", "cwd", "name"}]; the one with role "lead" leads,
    else the first.
    """
    if not members:
        raise HQError("adopt needs at least one --member.")
    sender = by or addr.whoami().address
    lead_index = next((i for i, m in enumerate(members) if m.get("role") == "lead"), 0)
    leader = members[lead_index]
    provider = leader.get("harness") or harness_mod.default()
    models.check_lead(provider, models.stored(provider, leader["session"]))
    lead_project = leader["project"]
    # Validate before anything is written. hq makes every address; a member gives at most a short name.
    names = [m.get("name") for m in members]
    if names[lead_index]:
        raise HQError("the lead takes no name; its address is project/<orchestration id>.")
    probe = [member_address(m["project"], "x", n) for m, n in zip(members, names)]
    if len(set(probe)) != len(probe):
        raise HQError("two members would share one address; give one a short name (project=SESSION:role:name).")
    sessions = [m["session"] for m in members]
    if len(set(sessions)) != len(sessions):
        raise HQError("one session is listed twice; a session is one agent.")
    check_free([], sessions)
    oid = _open(title, description, max_wait, sender, lead_project, adopted=True)
    addresses = [member_address(m["project"], oid, n) for m, n in zip(members, names)]
    for i, (m, a) in enumerate(zip(members, addresses)):
        role = "lead" if i == lead_index else (m.get("role") or "member")
        core.append(_member_event(oid, sender, a, role, m.get("harness") or harness_mod.default(),
                                  m["session"], m.get("cwd")))
        addr.bind_session(m["session"], a)
    return get(oid)


def create(title: str, description: str, lead_project: str, by: str,
           max_wait: float = DEFAULT_MAX_WAIT, **extra) -> Orch:
    """An orchestration whose lead is not the caller (the cockpit starts one and launches its lead;
    a receiver sets one up from intake with received=True and intake=<key>)."""
    addr.validate(lead_project)
    oid = _open(title, description, max_wait, by, lead_project, **extra)
    lead = member_address(lead_project, oid)
    core.append(_member_event(oid, by, lead, "lead", None, None, None))
    return get(oid)


def end(summary: str, oid: str | None = None, by: str | None = None) -> Orch:
    me = None if by else addr.whoami()
    o = get(oid) if oid else require(me)
    if not o.active:
        raise HQError(f"{o.id} has already ended.")
    core.append({"kind": "orch.end", "orch": o.id, "from": by or me.address, "summary": summary})
    return get(o.id)


def _head(cwd: str | None) -> str | None:
    from . import review
    return review.head(cwd)
