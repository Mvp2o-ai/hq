"""The message bus, addressed by project/task.

Delivery (who a message is *for*; everyone can still see all traffic with `inbox --all`):
  project/task  unread only for the agent bound to that address
  @orch         every member of that orchestration
  project       new work: only unbound agents of that project see it, and one claims it
  all           everyone, for awareness; never a work request
Read state belongs to the address, never to the project.
"""
from __future__ import annotations

import json
import time

from . import address as addr
from . import core, doorbell
from . import orch as orch_mod
from .core import HQError

# ----- Read state -------------------------------------------------------------


def _read_file(address: str):
    path = core.home() / "read"
    path.mkdir(exist_ok=True)
    return path / (address.replace("/", "__") + ".json")


def _load_read(address: str) -> tuple[int, set[int]]:
    try:
        data = json.loads(_read_file(address).read_text())
        return int(data.get("cursor", 0)), {int(s) for s in data.get("extra", [])}
    except (OSError, ValueError):
        return 0, set()


def is_read(address: str, seq: int) -> bool:
    cursor, extra = _load_read(address)
    return seq <= cursor or seq in extra


def mark_read(me: addr.Identity, seqs, events: list[dict]) -> None:
    """Record seqs as read, then move the cursor past every message that is read or not for me."""
    cursor, extra = _load_read(me.address)
    extra |= {s for s in seqs if s > cursor}
    ctx = context(events)
    for e in events:
        if e["seq"] <= cursor:
            continue
        if deliverable(e, me, *ctx) and e["seq"] not in extra:
            break
        cursor = e["seq"]
    _read_file(me.address).write_text(json.dumps(
        {"cursor": cursor, "extra": sorted(s for s in extra if s > cursor)}))


# ----- Delivery ---------------------------------------------------------------


def context(events: list[dict]) -> tuple[dict[int, str], dict[str, set[str]]]:
    claims = {e["ref"]: e["from"] for e in events if e.get("kind") == "claim"}
    return claims, orch_mod.groups(events)


def deliverable(e: dict, me: addr.Identity, claims: dict[int, str], groups: dict[str, set[str]]) -> bool:
    if e.get("kind") != "message" or e.get("from") == me.address:
        return False
    to = e["to"]
    if to == addr.BROADCAST or claims.get(e["seq"]) == me.address:
        return True
    if not me.bound:
        return to == me.project and e["seq"] not in claims
    if to == me.address:
        return True
    return to.startswith("@") and me.address in groups.get(to[1:], set())


def unread(me: addr.Identity, events: list[dict] | None = None) -> list[dict]:
    events = core.events() if events is None else events
    cursor, extra = _load_read(me.address)
    ctx = context(events)
    return [e for e in events
            if e["seq"] > cursor and e["seq"] not in extra and deliverable(e, me, *ctx)]


def find(seq: int, events: list[dict]) -> dict:
    for e in events:
        if e["seq"] == seq:
            return e
    raise HQError(f"no event {seq}.")


# ----- Sending ----------------------------------------------------------------


def _is_bare_project(to: str) -> bool:
    return "/" not in to and not to.startswith("@") and to not in (addr.BROADCAST, addr.HUMAN)


def send(to: str, title: str, body: str, reply_to: int | None = None, task: str | None = None,
         **extra) -> tuple[dict, list[str]]:
    """Append a message. Returns it plus notes (a binding made, agents woken)."""
    addr.validate(to)
    if not title.strip():
        raise HQError("a message needs a title.")
    if not body.strip():
        raise HQError("a message needs a body: an argument, --body, --file, or stdin.")
    events = core.events()
    me = addr.whoami()
    notes = []
    if to.startswith("@") and to[1:] not in orch_mod.fold(events):
        raise HQError(f"no orchestration {to[1:]!r}.")
    if reply_to is not None:
        find(reply_to, events)
        if not is_read(me.address, reply_to) and find(reply_to, events).get("from") != me.address:
            raise HQError(f"you have not read {reply_to}. Run `hq msg read {reply_to}` first.")
    if task is not None and not _is_bare_project(to):
        raise HQError("--task names the task of new work sent to a bare project; "
                      f"{to} already says who it is for.")

    # Sending never changes the sender's address. An unbound sender speaks as its bare project, so a
    # reply is new work for that project, claimed by whichever of its agents checks messages next.
    if _is_bare_project(to):
        task = task or me.task or addr.slug(title)

    record = {"kind": "message", "from": me.address, "to": to, "title": title.strip(), "body": body}
    if reply_to is not None:
        record["in_reply_to"] = reply_to
    if task is not None:
        record["task"] = task
    o = orch_mod.of(me, events)
    if to.startswith("@"):
        record["orch"] = to[1:]
    elif o is not None:
        record["orch"] = o.id
    record.update({k: v for k, v in extra.items() if v is not None})
    written = core.append(record)
    notes.extend(doorbell.ring(to, me.address, written["seq"]))
    return written, notes


def reply(seq: int, title: str, body: str) -> tuple[dict, list[str]]:
    events = core.events()
    original = find(seq, events)
    if original.get("kind") != "message":
        raise HQError(f"{seq} is a {original.get('kind')}, not a message."
                      + (" Answer a question with `hq answer`." if original.get("kind") == "ask" else ""))
    me = addr.whoami()
    if original["from"] == me.address:
        raise HQError(f"{seq} is your own message.")
    claims, _ = context(events)
    to = original["to"]
    if _is_bare_project(to) and claims.get(seq) != me.address:
        who = claims.get(seq)
        raise HQError(f"{seq} is new work for {to} claimed by {who}; leave it to them." if who else
                      f"{seq} is new work for {to}. Claim it first: `hq msg claim {seq}`.")
    project, task = addr.split(to)
    if task is not None and project == me.project and to != me.address:
        raise HQError(f"{seq} was for {to}, and you are {me.address}. Leave it to that agent.")
    return send(original["from"], title, body, reply_to=seq)


def claim(seq: int) -> tuple[dict, addr.Identity]:
    me = addr.whoami()
    if me.bound:
        raise HQError(f"you are working on {me.address}; new work is for an unbound agent. "
                      "Run `hq unbind` first if you have finished that task.")
    holder = {}

    def check(existing: list[dict]) -> None:
        original = find(seq, existing)
        if original.get("kind") != "message" or original["to"] != me.project:
            raise HQError(f"{seq} is not new work for {me.project}.")
        for e in existing:
            if e.get("kind") == "claim" and e["ref"] == seq:
                raise HQError(f"{seq} is already claimed by {e['from']}.")
        holder["original"] = original

    original = find(seq, core.events())
    task = original.get("task") or addr.slug(original.get("title", ""))
    core.append({"kind": "claim", "from": f"{me.project}/{task}", "ref": seq}, check)
    return holder["original"], addr.bind(task)


def stood_down(me: addr.Identity, events: list[dict]) -> bool:
    """The caller is a member that has stood down, or was stopped: it waits for nothing more."""
    o = orch_mod.of(me, events)
    return o is not None and o.members[me.address].done is not None


def wait(max_seconds: float, interval: float = 5.0) -> list[dict]:
    """Block until mail arrives for the caller; return it (marked read), or [] at max wait."""
    started = time.monotonic()
    while True:
        me = addr.whoami()
        events = core.events()
        mail = unread(me, events)
        if mail:
            mark_read(me, [e["seq"] for e in mail], events)
            return mail
        if stood_down(me, events):
            return []
        if time.monotonic() - started >= max_seconds:
            return []
        time.sleep(interval)


# ----- Formatting -------------------------------------------------------------


def fmt_full(e: dict) -> str:
    lines = [f"seq:   {e['seq']}", f"ts:    {e['ts']}", f"from:  {e['from']}", f"to:    {e['to']}"]
    for key in ("orch", "task", "in_reply_to", "answers", "dismisses"):
        if e.get(key) is not None:
            lines.append(f"{key + ':':<6} {e[key]}")
    lines += [f"title: {e.get('title', '')}", "---", e.get("body", "")]
    return "\n".join(lines)


def fmt_line(e: dict, mark: str = " ") -> str:
    kind = e.get("kind")
    head = f"{mark}[{e['seq']:>5}] {e['ts']}  {e.get('from', '?')}"
    if kind == "message":
        reply_mark = f"  ↩{e['in_reply_to']}" if e.get("in_reply_to") else ""
        return f"{head} → {e['to']}  | {e.get('title', '')}{reply_mark}"
    detail = {"progress": lambda: f"{e['pct']}% {e.get('note') or ''}",
              "status": lambda: e["note"], "ask": lambda: e["question"],
              "pause": lambda: e["reason"], "done": lambda: e.get("summary", ""),
              "claim": lambda: f"claimed {e['ref']}", "wake": lambda: f"woke {e['to']}",
              "orch.start": lambda: e["title"], "orch.member": lambda: f"{e['address']} ({e['role']})",
              "orch.end": lambda: e.get("summary", ""), "bind": lambda: "bound",
              "ask.closed": lambda: f"closed ask {e['ref']}",
              "awake": lambda: f"{e.get('minutes')}m: {e.get('reason')}",
              "awake.released": lambda: e.get("why", "")}.get(kind, lambda: "")()
    return f"{head}  {kind}: {detail}"
