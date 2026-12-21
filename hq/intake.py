"""Intake: work that arrives from outside (a ticket, a PR, a channel post) becomes a received orchestration.

Listeners are per source and know nothing of hq beyond `hq intake add`; hq knows nothing of the source.
An item is {source, kind, ref, url, title, body, meta, project}: the raw text and the source's metadata,
untouched. hq dedupes on source:ref, sends a new item to a receiver as new work with the guidance below,
and launches a session there to claim it. The receiver sets up the orchestration (`hq orch receive`) and
stands down; the orchestration's agents plan and ask, and build nothing until Sam presses Start.

The body and metadata live in ~/.hq/intake/ (a PR diff is large); the log keeps a summary and a hash.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from . import address as addr
from . import core, doorbell, harness, launch, projects, state
from . import orch as orch_mod
from .core import HQError
from .service import Job

SENDER = "hq/intake"
DEFAULT_RECEIVER = "hub"
MODES = ("live", "seed", "dry")       # seed: record as seen, launch nothing; dry: print only
KINDS = ("ticket", "pr", "thread", "message")
JOBS = [Job("listen", "intake: `hq listen --once` every intake.every; on across logins until stopped",
            lambda options: ["listen", "--once"], every="intake.every", at_login=True)]
_BOT = re.compile(r"(\[bot\]|^dependabot|^renovate|^github-actions)", re.I)


def key_of(source: str, ref: str) -> str:
    return f"{source}:{ref}"


def _dir() -> Path:
    path = core.home() / "intake"
    path.mkdir(exist_ok=True)
    return path


def _file(key: str) -> Path:
    return _dir() / (re.sub(r"[^A-Za-z0-9._-]+", "_", key) + ".json")


def _hash(item: dict) -> str:
    stable = {k: item.get(k) for k in ("title", "url", "body", "meta")}
    return hashlib.sha256(json.dumps(stable, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def index(events: list[dict]) -> dict[str, dict]:
    """key -> {"summary", "hash", "mode", "seq" (the new-work message), "orch"} from the log."""
    out: dict[str, dict] = {}
    for e in events:
        kind = e.get("kind")
        if kind == "intake":
            out[e["key"]] = {"summary": {"source": e.get("source"), "kind": e.get("item_kind"), "ref": e.get("ref"),
                                         "url": e.get("url"), "title": e.get("title")},
                             "hash": e["hash"], "mode": e["mode"], "seq": e.get("message"),
                             "project": e.get("project"), "orch": None, "ts": e["ts"]}
        elif kind == "intake.update" and e.get("key") in out:
            out[e["key"]]["hash"] = e["hash"]
            out[e["key"]]["summary"]["title"] = e.get("title") or out[e["key"]]["summary"]["title"]
        elif kind == "intake.receive" and e.get("key") in out:
            out[e["key"]].update(mode="live", seq=e.get("message"), project=e.get("project"))
        elif kind == "orch.start" and e.get("intake") in out:
            out[e["intake"]]["orch"] = e["orch"]
    return out


def _clean(item: dict) -> dict:
    if not isinstance(item, dict):
        raise HQError("an item is a JSON object: {source, kind, ref, url, title, body, meta, project}.")
    for field in ("source", "ref", "title"):
        if not str(item.get(field) or "").strip():
            raise HQError(f"an item needs {field}.")
    kind = str(item.get("kind") or "ticket")
    if kind not in KINDS:
        raise HQError(f"kind is one of {', '.join(KINDS)}; got {kind!r}.")
    meta = item.get("meta") or {}
    if not isinstance(meta, dict):
        raise HQError("meta is a JSON object: the source's fields, as it gave them.")
    return {"source": addr.slug(str(item["source"]), 24), "kind": kind, "ref": str(item["ref"]).strip(),
            "url": item.get("url") or None, "title": str(item["title"]).strip(), "body": str(item.get("body") or ""),
            "meta": meta, "project": (str(item.get("project") or "").strip() or None)}


def skip_reason(item: dict) -> str | None:
    """PRs are reviewed when people open them: not bots, and not hq's own orchestrations' branches."""
    if item["kind"] != "pr":
        return None
    meta = item["meta"]
    author = str(meta.get("author") or meta.get("user") or "")
    if _BOT.search(author):
        return f"opened by a bot ({author})"
    branch = str(meta.get("branch") or meta.get("head") or "")
    if branch.startswith(("hq-", "worktree-hq-")):
        return f"opened by an hq orchestration (branch {branch})"
    return None


def receiver_for(project: str | None) -> str:
    """The project named, when it is a repo here; else the default. Nothing maps a source's own names."""
    if project and addr.slug(project, 40) == project and (projects.dev_dir() / project).is_dir():
        return project
    return os.environ.get("HQ_INTAKE_DEFAULT") or DEFAULT_RECEIVER


def guidance(key: str, item: dict) -> str:
    what = {"pr": "a pull request to review. Set up an orchestrated review: who reviews which part of the diff, "
                  "in which repo. The review itself starts when Sam presses Start.",
            "ticket": "a ticket. Set up the orchestration that will do it.",
            }.get(item["kind"], "a request. Set up the orchestration that will handle it.")
    return f"""New work from {item['source']} ({item['kind']} {item['ref']}): {item['title']}
{item['url'] or ''}

It is {what}

You are the receiver: you set the orchestration up, you do not do the work, and you need not be in it.
You may be the wrong project for this; that is fine, you decide who leads.

1. Read the item: `hq intake show {key}` (the raw text and the source's metadata).
2. Decide the lead project and any other projects it needs. If the metadata names a project, start
   there; repos are in {projects.dev_dir()}. `hq orchs` shows what is already running.
3. Set it up: `hq orch receive --intake {key} --title "<short title>" --description "<the goal>"
   --lead <project> [--member <project> ...]`. It is created as received (queued for Sam) and its lead
   is launched to plan with the members it needs. Nothing is built until Sam presses Start.
4. Stand down: `hq unbind`, and end your turn.

Do not change code, make branches, deploy, or reply in {item['source']}.
"""


def _launch_receiver(project: str, seq: int, item: dict) -> str:
    path = projects.dev_dir() / project
    if not path.is_dir():
        return f"no folder {path}; new work {seq} waits for any {project} agent to claim it"
    env = {"HQ_HOME": str(core.home())} if os.environ.get("HQ_HOME") else {}
    prompt = (f"hq: new work for {project} arrived from {item['source']}: {item['title']}. "
              f"Run `hq msg claim {seq}`, then `hq msg read {seq}` and follow it.")
    try:
        live = harness.adapter("claude").launch(str(path), f"Receive · {item['title'][:60]}", env, prompt)
    except HQError as exc:
        return f"could not launch a receiver in {project} ({exc}); new work {seq} waits to be claimed"
    return f"launched receiver session {live.session[:8]} in {project}"


def _send_new_work(key: str, item: dict) -> tuple[dict, str]:
    project = receiver_for(item["project"])
    task = addr.slug(f"{item['source']}-{item['ref']}", 40)
    rec = core.append({"kind": "message", "from": SENDER, "to": project, "title": f"Received: {item['title']}",
                       "body": guidance(key, item), "task": task, "intake": key})
    return rec, project


def add(raw: dict, mode: str | None = None) -> dict:
    """Take one item from a listener. Returns {"key", "status", "notes"}; status is received, seeded,
    updated, unchanged, skipped or (dry run) would-receive / would-update."""
    mode = mode or os.environ.get("HQ_INTAKE_MODE") or "live"
    if mode not in MODES:
        raise HQError(f"intake mode is one of {', '.join(MODES)}.")
    item = _clean(raw)
    key = key_of(item["source"], item["ref"])
    reason = skip_reason(item)
    if reason:
        return {"key": key, "status": "skipped", "notes": [reason]}
    digest = _hash(item)
    known = index(core.events()).get(key)
    if known and known["hash"] == digest:
        return {"key": key, "status": "unchanged", "notes": []}
    if mode == "dry":
        return {"key": key, "status": "would-update" if known else "would-receive",
                "notes": [f"{item['kind']} {item['ref']}: {item['title']} → {receiver_for(item['project'])}"]}
    _file(key).write_text(json.dumps({"key": key, **item}, indent=1, ensure_ascii=False))
    summary = {"source": item["source"], "item_kind": item["kind"], "ref": item["ref"], "url": item["url"],
               "title": item["title"]}            # item_kind: "kind" is the event's own
    if known:
        core.append({"kind": "intake.update", "from": SENDER, "key": key, "hash": digest, "title": item["title"]})
        return {"key": key, "status": "updated", "notes": _forward_update(key, known, item)}
    if mode == "seed":
        core.append({"kind": "intake", "from": SENDER, "key": key, "hash": digest, "mode": "seed",
                     "project": item["project"], **summary})
        return {"key": key, "status": "seeded", "notes": []}
    rec, project = _send_new_work(key, item)
    core.append({"kind": "intake", "from": SENDER, "key": key, "hash": digest, "mode": "live",
                 "project": project, "message": rec["seq"], **summary})
    return {"key": key, "status": "received", "notes": [f"new work {rec['seq']} → {project}",
                                                         _launch_receiver(project, rec["seq"], item)]}


def _forward_update(key: str, known: dict, item: dict) -> list[str]:
    """A changed item goes to its orchestration (which wakes its agents), or to whoever claimed it."""
    body = (f"{item['source']} {item['kind']} {item['ref']} changed: {item['title']}\n{item['url'] or ''}\n\n"
            f"`hq intake show {key}` has the new text and metadata.")
    events = core.events()
    orchs = orch_mod.fold(events)
    o = orchs.get(known["orch"] or "")
    if o is not None and o.active:
        to = f"@{o.id}"
    else:
        claimant = next((e["from"] for e in events if e.get("kind") == "claim" and e.get("ref") == known["seq"]), None)
        if claimant is None:
            return ["recorded; nobody has it yet"]
        to = claimant
    rec = core.append({"kind": "message", "from": SENDER, "to": to, "title": f"Updated: {item['title']}",
                       "body": body, "intake": key, **({"orch": o.id} if to.startswith("@") else {})})
    return [f"update {rec['seq']} → {to}", *doorbell.ring(to, SENDER, rec["seq"])]


def receive(key: str) -> dict:
    """Bring in by hand an item that was seeded (seen before the listener went live)."""
    known = index(core.events()).get(key)
    if known is None:
        raise HQError(f"no intake {key!r}. `hq intake list` shows them.")
    if known["mode"] == "live":
        raise HQError(f"{key} was already received (new work {known['seq']}).")
    item = load(key)
    rec, project = _send_new_work(key, item)
    core.append({"kind": "intake.receive", "from": SENDER, "key": key, "message": rec["seq"], "project": project})
    return {"key": key, "status": "received", "notes": [f"new work {rec['seq']} → {project}",
                                                        _launch_receiver(project, rec["seq"], item)]}


def load(key: str) -> dict:
    try:
        return json.loads(_file(key).read_text())
    except FileNotFoundError:
        raise HQError(f"no intake {key!r}. `hq intake list` shows them.") from None


def setup(key: str, title: str, description: str, lead: str, members: list[str]) -> orch_mod.Orch:
    """`hq orch receive`: the receiver creates the received orchestration and launches its lead to plan.
    The receiver does not join."""
    load(key)
    known = index(core.events()).get(key) or {}
    if known.get("orch"):
        o = orch_mod.get(known["orch"])
        if o.active:
            raise HQError(f"{key} already has the orchestration {o.id} ({o.title}).")
    path = projects.dev_dir() / lead
    if not path.is_dir():
        raise HQError(f"no folder {path} for the lead; name a repo in {projects.dev_dir()}.")
    for p in members:
        addr.validate(p)
    by = addr.whoami().address
    o = orch_mod.create(title, description, lead, by, received=True, intake=key)
    launch.launch_member(o, o.members[o.lead], str(path),
                         prompt=launch.received_lead_kickoff(o, [p for p in members if p != lead]))
    return orch_mod.get(o.id)


def go(oid: str, by: str) -> list[str]:
    """Sam's Start on a received orchestration: every member is woken to do the work it planned."""
    snap = state.snapshot()
    o = snap.orchs.get(oid)
    if o is None:
        raise HQError(f"no orchestration {oid!r}.")
    if not o.queued:
        raise HQError(f"{oid} is not waiting to start.")
    core.append({"kind": "orch.go", "orch": oid, "from": by})
    snap = state.snapshot()
    o = snap.orchs[oid]
    return doorbell.wake(snap, [(o, m) for m in o.members.values()], by,
                         f"hq: Sam started \"{o.title}\" ({oid}). You are {{address}}. Run `hq msg read` for his "
                         "answers, then do the work you planned. Report with `hq progress` and `hq status`; "
                         "`hq done` when your part has shipped.") or ["nobody to wake"]


# ----- Listeners -----------------------------------------------------------------------------------------


def listener_dir() -> Path:
    return Path(__file__).parent / "listeners"


def listeners() -> dict[str, dict]:
    """name -> {"tools": [...], "prompt": str}, from listeners/<name>.md (a `tools:` line in front matter)."""
    out = {}
    for path in sorted(listener_dir().glob("*.md")):
        text = path.read_text()
        tools: list[str] = []
        if text.startswith("---\n"):
            head, _, text = text[4:].partition("\n---\n")
            for line in head.splitlines():
                if line.startswith("tools:"):
                    tools = [t.strip() for t in line[6:].split(",") if t.strip()]
        out[path.stem] = {"tools": tools, "prompt": text.strip()}
    return out


def listen_once(names: list[str] | None, mode: str, model: str = "haiku") -> dict[str, str]:
    """Run each listener's turn once. Returns name -> what it said (its last lines)."""
    found = listeners()
    unknown = [n for n in names or [] if n not in found]
    if unknown:
        raise HQError(f"no listener {', '.join(unknown)}; known: {', '.join(found)}.")
    out = {}
    for name in names or list(found):
        spec = found[name]
        try:
            text = harness.adapter("claude").run_turn(
                spec["prompt"], str(core.home()), model, [*spec["tools"], "Bash(hq intake add:*)"],
                {"HQ_INTAKE_MODE": mode})
        except HQError as exc:
            text = f"failed: {exc}"
        out[name] = text.strip()
    return out
