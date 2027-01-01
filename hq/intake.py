"""Intake: work that arrives from outside (a ticket, a PR, a channel post) becomes a received orchestration.

Listeners are per source and know nothing of hq beyond `hq intake add`; hq knows nothing of the source.
An item is {source, kind, ref, url, title, body, meta, project}: the raw text and the source's metadata,
untouched. hq dedupes on source:ref, sends a new item to a receiver as new work with the guidance below,
and launches a session there to claim it. The receiver sets up the orchestration (`hq orch receive`) and
stands down; the orchestration's agents plan and ask, and build nothing until the person presses Start.

The body and metadata live in ~/.hq/intake/ (a PR diff is large); the log keeps a summary and a hash.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from . import address as addr
from . import config, core, doorbell, harness, launch, models, projects, service, state
from . import orch as orch_mod
from .core import HQError

SENDER = "hq/intake"
MODES = ("live", "seed", "dry")       # seed: record as seen, launch nothing; dry: print only
KINDS = ("ticket", "pr", "thread", "message")
JOBS = [service.Job("listen", "intake: `hq listen --once` every intake.every; on across logins until stopped",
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
    if project and addr.slug(project, 40) == project and projects.where(project):
        return project
    receiver = os.environ.get("HQ_INTAKE_DEFAULT") or config.get("intake.receiver")
    if not receiver:
        raise HQError(f"no receiver for new work: set intake.receiver (a repo's name) in "
                      f"{core.home() / config.FILE}.")
    return receiver


def guidance(key: str, item: dict) -> str:
    what = {"pr": "a pull request to review. Set up an orchestrated review: who reviews which part of the diff, "
                  f"in which repo. The review itself starts when {addr.NAME} presses Start.",
            "ticket": "a ticket. Set up the orchestration that will do it.",
            }.get(item["kind"], "a request. Set up the orchestration that will handle it.")
    return f"""New work from {item['source']} ({item['kind']} {item['ref']}): {item['title']}
{item['url'] or ''}

It is {what}

You are the receiver: you set the orchestration up, you do not do the work, and you need not be in it.
You may be the wrong project for this; that is fine, you decide who leads.

Use hq's MCP tools, named as its commands (`intake_show` is `hq intake show`); the `hq` CLI has the same.

1. Read the item: `intake_show` (key {key}): the raw text and the source's metadata.
2. Decide the lead project and any other projects it needs. If the metadata names a project, start
   there; {projects.where_text()}. `orchs` shows what is already running.
3. Set it up: `orch_receive` (intake {key}, title "<short title>", description "<the goal>", lead <project>,
   member [<project>, ...]). It is created as received (queued for {addr.NAME}) and its lead is launched to
   plan with the members it needs. Nothing is built until {addr.NAME} presses Start.
4. Stand down: `unbind`, and end your turn.

Do not change code, make branches, deploy, or reply in {item['source']}.
"""


def _launch_receiver(project: str, seq: int, item: dict) -> str:
    path = projects.where(project)
    if not path:
        return f"no folder found for {project}; new work {seq} waits for any {project} agent to claim it"
    env = {"HQ_HOME": str(core.home())} if os.environ.get("HQ_HOME") else {}
    prompt = (f"hq: new work for {project} arrived from {item['source']}: {item['title']}. "
              f"Claim it with hq's `msg_claim` tool (seq {seq}), then read it with `msg_read` (seqs [{seq}]) and "
              f"follow it. The CLI has the same: `hq msg claim {seq}`, `hq msg read {seq}`.")
    try:
        live = harness.adapter().launch(str(path), f"Receive · {item['title'][:60]}", env, prompt)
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
    path = projects.where(lead)
    if not path:
        raise HQError(f"no folder found for the lead {lead}: name a repo an agent has worked in, or add its "
                      f"folder to projects.root in {core.home() / config.FILE}.")
    for p in members:
        addr.validate(p)
    by = addr.whoami().address
    models.select(harness.default(), None, True)
    o = orch_mod.create(title, description, lead, by, received=True, intake=key)
    launch.launch_member(o, o.members[o.lead], str(path),
                         prompt=launch.received_lead_kickoff(o, [p for p in members if p != lead]))
    return orch_mod.get(o.id)


def go(oid: str, by: str) -> list[str]:
    """The person's Start on a received orchestration: every member is woken to do the work it planned."""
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
                         f"hq: {addr.NAME} started \"{o.title}\" ({oid}). You are {{address}}. Read {addr.NAME}'s answers "
                         f"with hq's `msg_read` tool (the CLI: `hq msg read`), then do the work you planned. Report "
                         "with `progress` and `status`; `done` when your part has shipped.") or ["nobody to wake"]


# ----- Listeners -----------------------------------------------------------------------------------------


_SETTING = re.compile(r"\{\{([a-z_]+)\}\}")


def listener_dirs() -> list[Path]:
    """Where listeners come from, in order: the shipped ones, then the person's (~/.hq/listeners), which
    add a listener or replace a shipped one of the same name."""
    return [Path(__file__).parent / "listeners", core.home() / "listeners"]


def listeners() -> dict[str, dict]:
    """name -> {"tools": [...], "prompt": str, "missing": [...]}, from <name>.md.

    Front matter: `tools:` names the tools the turn may use; any other `key: value` line is a setting
    with its default (empty means the person must set it). The text says {{key}}; the person's values
    come from [listeners.<name>] in config.toml.
    """
    files = {p.stem: p for d in listener_dirs() for p in sorted(d.glob("*.md"))}
    out = {}
    for name, path in sorted(files.items()):
        text = path.read_text()
        tools: list[str] = []
        settings: dict[str, str] = {}
        if text.startswith("---\n"):
            head, _, text = text[4:].partition("\n---\n")
            for line in head.splitlines():
                key, sep, value = line.partition(":")
                if not sep:
                    continue
                if key.strip() == "tools":
                    tools = [t.strip() for t in value.split(",") if t.strip()]
                else:
                    settings[key.strip()] = value.strip()
        mine = (config.load().get("listeners") or {}).get(name) or {}
        settings.update({k: str(v) for k, v in mine.items()})
        missing = sorted({k for k in _SETTING.findall(text) if not settings.get(k)})
        prompt = _SETTING.sub(lambda m: settings.get(m.group(1)) or m.group(0), text)
        out[name] = {"tools": tools, "prompt": prompt.strip(), "missing": missing}
    return out


def _checks() -> list[dict]:
    from .setup import result
    sources = config.get("intake.sources")
    on = any(r["on"] for r in service.status(["listen"]))
    if not on and not sources:
        return [result("intake", "ok", "off (`hq service start listen` turns it on)")]
    out = []
    receiver = os.environ.get("HQ_INTAKE_DEFAULT") or config.get("intake.receiver")
    if not receiver or not projects.where(receiver):
        out.append(result("intake receiver", "fail", f"{receiver or 'not set'}: no folder found for it",
                          f"set intake.receiver in {core.home() / config.FILE}"))
    found = listeners()
    names = sources or list(found)
    adapter = harness.adapter(config.get("intake.harness"))
    try:
        connected = adapter.connectors() if "connectors" in adapter.can else None
    except HQError as exc:
        connected, out = None, out + [result("intake connectors", "warn", f"could not list them: {exc}")]
    for name in names:
        spec = found.get(name)
        if spec is None:
            out.append(result(f"listener {name}", "fail", "no such listener", "take it out of intake.sources"))
            continue
        if spec["missing"]:
            out.append(result(f"listener {name}", "fail", "settings missing: " + ", ".join(spec["missing"]),
                              f"set them under [listeners.{name}] in {core.home() / config.FILE}"))
            continue
        servers = sorted({harness.connector_key(t) for t in spec["tools"] if t.startswith("mcp__")})
        lacking = [s for s in servers if connected is not None and s not in connected]
        if lacking:
            out.append(result(f"listener {name}", "fail", f"{adapter.name} has no connected {', '.join(lacking)}",
                              f"connect it in {adapter.name} (for Claude Code: `claude mcp add`, or /mcp)"))
        else:
            out.append(result(f"listener {name}", "ok", "ready" + ("" if connected is not None else
                                                                 f" (cannot check {adapter.name}'s connectors)")))
    return out


CHECKS = [_checks]


def listen_once(names: list[str] | None, mode: str, model: str = "haiku") -> dict[str, str]:
    """Run each listener's turn once. Returns name -> what it said (its last lines)."""
    found = listeners()
    unknown = [n for n in names or [] if n not in found]
    if unknown:
        raise HQError(f"no listener {', '.join(unknown)}; known: {', '.join(found)}.")
    out = {}
    for name in names or list(found):
        spec = found[name]
        if spec["missing"]:
            out[name] = ("not run: set " + ", ".join(f"listeners.{name}.{k}" for k in spec["missing"])
                         + f" in {core.home() / config.FILE}")
            continue
        try:
            text = harness.adapter(config.get("intake.harness")).run_turn(
                spec["prompt"], str(core.home()), model, [*spec["tools"], "Bash(hq intake add:*)"],
                {"HQ_INTAKE_MODE": mode})
        except HQError as exc:
            text = f"failed: {exc}"
        out[name] = text.strip()
    return out
