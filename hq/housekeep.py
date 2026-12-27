"""Housekeeping: once an hour, a look across every active orchestration for conflict, overlap or duplicated work.

High level only: each orchestration's title, description, lead, members' projects and roles, statuses and
progress notes (what `hq state` shows), never a transcript or code. One headless turn of the default harness
(its profile's `headless` command, with no tools) reads them and answers in JSON; hq sends each concern to the
leads of the orchestrations it names, from hq/housekeeping. It fixes nothing, decides nothing and never writes
to a member.

Cheap: no turn when fewer than two orchestrations are active, or when none of what it reads has changed since
its last run. Never twice: each concern names one pair of orchestrations, a pair is flagged once
(`housekeep` events in the log remember it), and the turn is told which pairs were flagged already.

The cockpit runs it every `housekeep.every` (1h), with the stall ping: starting the cockpit starts both.
`hq housekeep` runs it once by hand; --dry-run prints what it would send.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import re

from . import address as addr
from . import config, core, doorbell, harness, state
from .core import HQError

SENDER = "hq/housekeeping"
MAX_CONCERN = 600
_tried = 0.0                     # when this process last tried, so a skipped run waits its hour too

PROMPT = """You look after a set of software-agent orchestrations running at the same time on one person's
machine. Each one is a group of agents working on a goal in one or more repositories (projects). Below is
what each says about itself, nothing more.

Your one job: spot potential CONFLICTS between orchestrations: two changing the same thing in the same
project, one undoing or contradicting another, or the same work being done twice. Unrelated work in the same
project is fine; so is one orchestration simply using another's result. Only flag what a lead would want to
know now. When in doubt, say nothing.

Already raised (never raise these pairs again):
{flagged}

Orchestrations (JSON):
{orchs}

Answer with ONLY a JSON array, no prose. Each item names exactly two orchestrations: {{"orchs": ["<id>",
"<id>"], "concern": "<one or two sentences to the leads: what overlaps and why it matters>"}}. Each pair at
most once. An empty array [] when nothing conflicts."""


def summary(data: dict) -> list[dict]:
    """What housekeeping reads of each active orchestration: no times, so it changes only when they do."""
    return [{"id": o["id"], "title": o["title"], "description": o["description"], "lead": o["lead"],
             "health": o["health"], "progress": o["progress"], "note": o["note"],
             "members": [{"project": m["project"], "role": m["role"], "state": m["state"], "status": m["status"],
                          "note": m["progress_note"]} for m in o["members"]]}
            for o in data["orchestrations"]]


def digest(orchs: list[dict]) -> str:
    return hashlib.sha256(json.dumps(orchs, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def _pairs(ids) -> set[tuple[str, str]]:
    return {tuple(sorted(p)) for p in itertools.combinations(sorted(set(ids)), 2)}


def history(events: list[dict]) -> tuple[dict | None, set[tuple[str, str]]]:
    """The last run and every pair of orchestrations flagged so far (a flag of three, from v0.1.32, counts
    as each of its pairs)."""
    last, flagged = None, set()
    for e in events:
        if e.get("kind") == "housekeep":
            last = e
            for f in e.get("flags", []):
                flagged |= _pairs(f["orchs"])
    return last, flagged


def parse(text: str, known: set[str], flagged: set[tuple[str, str]]) -> list[dict]:
    """The turn's JSON answer, kept to concerns that name exactly two known orchestrations, a pair not flagged
    before nor already in this answer."""
    match = re.search(r"\[.*\]", text, re.S)
    if not match:
        raise HQError(f"housekeeping's turn did not answer in JSON: {text.strip()[:300]}")
    try:
        items = json.loads(match.group(0))
    except ValueError as exc:
        raise HQError(f"housekeeping's turn answered JSON hq cannot read: {exc}") from exc
    out, seen = [], set(flagged)
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        ids = sorted({str(i) for i in item.get("orchs") or [] if str(i) in known})
        concern = " ".join(str(item.get("concern") or "").split())[:MAX_CONCERN]
        if len(ids) != 2 or not concern or tuple(ids) in seen:
            continue
        seen.add(tuple(ids))
        out.append({"orchs": ids, "concern": concern})
    return out


def message(flag: dict, oid: str, orchs: dict[str, dict]) -> tuple[str, str]:
    other = orchs[next(i for i in flag["orchs"] if i != oid)]
    return (f"Possible overlap with {other['id']}",
            f"{flag['concern']}\n\nThe other orchestration: {other['id']} ({other['title']}, lead "
            f"{other['lead']}). hq's hourly housekeeping noticed this from "
            "titles, descriptions and statuses only; it may be wrong. Check with that lead if it matters "
            f"(`msg_send`); nothing has been changed or decided, and {addr.NAME} decides anything that is "
            "theirs. No reply to hq is needed.")


def run(dry_run: bool = False, model: str | None = None) -> list[str]:
    """One housekeeping pass. Returns what it did (or, dry, what it would send)."""
    events = core.events()
    orchs = summary(state.state())
    if len(orchs) < 2:
        return [f"skipped: {len(orchs)} active orchestration{'' if len(orchs) == 1 else 's'}"]
    last, flagged = history(events)
    now = digest(orchs)
    if last is not None and now == last.get("digest"):
        return ["skipped: nothing changed since the last run"]
    prompt = PROMPT.format(flagged="\n".join(f"- {a} and {b}" for a, b in sorted(flagged)) or "(none)",
                           orchs=json.dumps(orchs, indent=1, ensure_ascii=False))
    name = config.get("housekeep.harness")
    text = harness.adapter(name).run_turn(prompt, str(core.home()), model or config.get("housekeep.model"), [],
                                          {})
    flags = parse(text, {o["id"] for o in orchs}, flagged)
    by_id = {o["id"]: o for o in orchs}
    notes = []
    for flag in flags:
        for oid in flag["orchs"]:
            title, body = message(flag, oid, by_id)
            lead = by_id[oid]["lead"]
            if dry_run:
                notes.append(f"would send to {lead}: {title}\n    {body}")
                continue
            rec = core.append({"kind": "message", "from": SENDER, "to": lead, "orch": oid, "title": title,
                               "body": body})
            notes += [f"sent {rec['seq']} → {lead}: {title}", *doorbell.ring(lead, SENDER, rec["seq"])]
    if dry_run:
        return notes or ["nothing to flag"]
    core.append({"kind": "housekeep", "from": SENDER, "digest": now, "flags": flags,
                 "note": f"{len(orchs)} orchestrations, {len(flags)} flagged"})
    return notes or [f"nothing to flag across {len(orchs)} orchestrations"]


def tick() -> list[str]:
    """The cockpit, once a minute: a run once `housekeep.every` has passed since the last one (in the log, so a
    restarted cockpit keeps the hour) and since this process last tried (a skipped run records nothing)."""
    global _tried
    every = core.parse_duration(str(config.get("housekeep.every")))
    at = core.now()
    last, _ = history(core.events())
    if at - _tried < every or (last is not None and at - core.parse_iso(last["ts"]) < every):
        return []
    _tried = at
    return run()


def cmd_housekeep(args) -> None:
    for line in run(args.dry_run, args.model):
        print(f"[{core.iso(core.now())}] {line}", flush=True)


def commands(sub, cmd) -> None:
    sp = cmd(sub, "housekeep", cmd_housekeep, "look across active orchestrations for conflicts, overlap or "
             "duplicated work and tell the affected leads (one headless turn; skipped when fewer than two are "
             "active or nothing changed). The cockpit runs it every housekeep.every")
    sp.add_argument("--dry-run", action="store_true", help="print what it would send; send and record nothing")
    sp.add_argument("--model", help="default: housekeep.model in ~/.hq/config.toml, else the harness profile's")
