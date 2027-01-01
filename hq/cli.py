"""hq: local agent HQ. The message bus, orchestrations, questions and keep-awake for every agent
on this Mac, and the state the CLI Cockpit shows.

hq gives every agent its address: project/<orch id> in an orchestration, project/<orch id>.<name> for a
second agent from the same project.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
import time
from pathlib import Path

from . import __version__
from . import address as addr
from . import awake, bus, config, core, harness, intake, launch, mac, parts, projects, review, seat, service, state, sweep, verbs
from . import models, outcomes, search
from . import orch as orch_mod
from .core import HQError, fmt_duration, parse_duration


def out(args, data, text: str) -> None:
    print(json.dumps(data, indent=1, ensure_ascii=False) if getattr(args, "json", False) else text)


def notes_text(notes: list[str]) -> str:
    return "".join(f"\n  {n}" for n in notes)


def body_from(args) -> str:
    given = [x for x in (args.body_arg, args.body, args.file) if x is not None]
    if len(given) > 1:
        raise HQError("give the body one way: argument, --body, --file, or stdin.")
    if args.file is not None:
        try:
            return Path(args.file).read_text(encoding="utf-8")
        except OSError as exc:
            raise HQError(f"cannot read --file: {exc}") from exc
    if given:
        return given[0]
    return "" if sys.stdin.isatty() else sys.stdin.read()


# ----- Identity -----------------------------------------------------------------


def cmd_whoami(args):
    me = addr.whoami()
    out(args, me.__dict__, f"{me.address}  ({me.source}{', session ' + me.session[:8] if me.session else ''})")


def cmd_bind(args):
    me = addr.bind(args.task)
    print(f"bound: {me.address} (by {me.source})")


def cmd_unbind(args):
    print(f"unbound: you are {addr.unbind().address}")


# ----- Bus ----------------------------------------------------------------------


def _attached(rec: dict) -> str:
    files = rec.get("attachments") or []
    return f" (+{len(files)} file{'s' if len(files) > 1 else ''}: {', '.join(a['name'] for a in files)})" if files else ""


def cmd_msg_send(args):
    rec, notes = bus.send(args.to, args.title, body_from(args), reply_to=args.reply_to, task=args.task,
                          attach=args.attach)
    print(f"sent {rec['seq']} → {rec['to']}: {rec['title']}{_attached(rec)}{notes_text(notes)}")
    return rec


def cmd_msg_reply(args):
    rec, notes = bus.reply(args.seq, args.title, body_from(args), attach=args.attach)
    print(f"sent {rec['seq']} → {rec['to']} (reply to {args.seq}): {rec['title']}{_attached(rec)}{notes_text(notes)}")
    return rec


def _print_messages(records: list[dict]) -> None:
    print(("\n\n" + "=" * 60 + "\n\n").join(bus.fmt_full(e) for e in records))


def cmd_msg_read(args):
    me = addr.whoami()
    events = core.events()
    if args.seqs:
        records = [bus.find(s, events) for s in sorted(set(args.seqs))]
    else:
        records = bus.unread(me, events)
    if not records:
        print(f"No unread messages for {me.address}.")
        return
    if args.json:
        print(json.dumps(records, indent=1, ensure_ascii=False))
    else:
        _print_messages(records)
    bus.mark_read(me, [e["seq"] for e in records], events)


def cmd_msg_peek(args):
    events = core.events()
    _print_messages([bus.find(s, events) for s in sorted(set(args.seqs))])


def cmd_msg_inbox(args):
    me = addr.whoami()
    events = core.events()
    if args.all:
        claims, groups = bus.context(events)
        shown = events[-args.last:] if args.last else events
        if args.json:
            print(json.dumps(shown, indent=1, ensure_ascii=False))
            return
        for e in shown:
            mark = "*" if bus.deliverable(e, me, claims, groups) and not bus.is_read(me.address, e["seq"]) else " "
            print(bus.fmt_line(e, mark))
        print(f"\n(* = unread for {me.address}; log: {core.log_path()})")
        return
    mail = bus.unread(me, events)
    if args.json:
        print(json.dumps(mail, indent=1, ensure_ascii=False))
        return
    print(f"# Inbox for {me.address}")
    if not mail:
        print("No unread messages.")
        return
    for e in mail:
        print(bus.fmt_line(e))
    print(f"\n{len(mail)} unread. Read them with: hq msg read")


def cmd_msg_claim(args):
    original, me = bus.claim(args.seq)
    print(f"claimed {args.seq}; you are now {me.address}\n")
    print(bus.fmt_full(original))
    bus.mark_read(me, [args.seq], core.events())


# ----- Orchestrations -----------------------------------------------------------


def _member_spec(spec: str) -> dict:
    """project=SESSION[:role[:name]]"""
    project, sep, rest = spec.partition("=")
    if not sep or not rest:
        raise HQError(f"--member {spec!r}: use project=SESSION_ID[:role[:name]].")
    session, _, more = rest.partition(":")
    role, _, name = more.partition(":")
    return {"project": project, "session": session, "role": role or None, "name": name or None}


def cmd_orch_start(args):
    if args.lead:
        _start_with_lead(args)
        return
    for flag in ("member", "cwd", "brief", "brief_file", "harness", "model", "permission_mode"):
        value = getattr(args, flag)
        if value or (flag == "model" and value is not None):
            raise HQError(f"--{flag.replace('_', '-')} goes with --lead (a new lead session). Leading it yourself, "
                          "add members with `hq orch add`.")
    o = orch_mod.start(args.title, args.description, parse_duration(args.max_wait))
    out(args, {"id": o.id, "lead": o.lead},
        f"started {o.id}: {o.title}\nyou are {o.lead} (lead). Lead it with the orchestrate skill (\"Create an "
        f"orchestration\"); staff with worker-selection. Add members with `hq orch add <project> --cwd DIR "
        f"--brief-file F --launch`.")


def _start_with_lead(args):
    """Any agent starts an orchestration led by a new session in --lead's project, and stays out of it."""
    def project(repo: str, cwd: str | None = None) -> dict:
        found = cwd or projects.where(repo)
        return {"repo": repo, "path": str(found) if found else None}
    brief = Path(args.brief_file).read_text(encoding="utf-8") if args.brief_file else args.brief
    o, live = launch.start_with_lead(
        args.title, args.description, project(args.lead, args.cwd), [project(r) for r in args.member or []],
        addr.whoami().address, parse_duration(args.max_wait), args.harness, args.permission_mode, brief, model=args.model)
    out(args, {"id": o.id, "lead": o.lead, "session": live.session},
        f"started {o.id}: {o.title}\n  lead {o.lead} launched ({live.harness} session {live.session} in "
        f"{live.cwd}); it shows in the cockpit and brings in the members.\n  You are not in it.")


def cmd_orch_add(args):
    if not args.launch and (args.model is not None or args.task_type or args.rationale):
        raise HQError("--model, --task-type and --rationale require --launch.")
    if args.launch:
        if args.role == "lead":
            raise HQError("Use orch start --lead for a lead.")
        models.select(args.harness or harness.default(), args.model, False)
    if args.launch and not args.cwd:
        found = projects.where(args.project)
        if not found:
            raise HQError(f"--launch needs --cwd: no folder found for {args.project} (no agent has worked in it).")
        args.cwd = str(found)
    if args.session and args.launch:
        raise HQError("--session seats a session that exists; --launch starts a new one. Pick one.")
    if args.session:                       # the same as `hq orch seat`, checks included
        o, m, notes = seat.seat(args.session, args.orch, args.project, args.name, role=args.role, cwd=args.cwd)
        lines = [f"added {m.address} ({m.role}) to {o.id}", *notes]
    else:
        o, m = orch_mod.add(args.project, args.role, args.orch, args.harness, None, args.cwd, args.name)
        lines = [f"added {m.address} ({m.role}) to {o.id}"]
    if args.brief is not None or args.brief_file is not None:
        brief = Path(args.brief_file).read_text(encoding="utf-8") if args.brief_file else args.brief
        rec, _ = bus.send(m.address, f"Brief: {o.title}", brief)
        lines.append(f"brief sent as {rec['seq']}")
    if args.launch:
        live = launch.launch_member(o, m, args.cwd, args.harness, args.permission_mode,
                                    worktree=not args.no_worktree, model=args.model, task_type=args.task_type,
                                    rationale=args.rationale)
        lines.append(f"launched {live.harness} session {live.session} in {live.cwd}")
    print("\n".join(lines))


def cmd_orch_verify(args):
    verbs.verify(args.address, args.verdict)
    print(f"Recorded the lead's check of {args.address}: {args.verdict}")


def cmd_orch_seat(args):
    o, m, notes = seat.seat(args.session, args.orch, args.project, args.name, args.replace, args.role)
    out(args, {"orch": o.id, "address": m.address, "session": m.session, "notes": notes}, "\n".join(notes))


def cmd_bring(args):
    if args.cancel:
        seat.unbring(args.session)
        print(f"stopped waiting to bring {args.session}")
    else:
        print(seat.bring(args.session))


def cmd_orch_transfer(args):
    me = addr.whoami()
    oid = args.orch or orch_mod.require(me).id
    by = addr.HUMAN if not me.session and typed_at_a_terminal() else me.address
    live, notes = seat.continue_member(oid, args.address, by, args.harness, args.session, args.model)
    out(args, {"session": live.session, "harness": live.harness, "notes": notes}, "\n".join(notes))


def cmd_transcript(args):
    name, cwd = seat.locate(args.session, args.harness)
    info = seat.history(args.session, name, cwd)
    out(args, info, f"{name} {args.session} ({info['format']})\n{info['path']}\n{info['hint']}".strip())


def cmd_resume(args):
    live = seat.find(args.session)
    if live is None and len(args.session) < 32:
        raise HQError(f"{args.session} is not listed; give the full session id to resume a stopped one.")
    name, folder = (args.harness, None) if live else seat.locate(args.session, args.harness)
    sid = seat.resume(live.session if live else args.session, args.prompt, args.cwd or folder, name, live=live)
    print(f"resumed {sid[:8]} in the background")


def cmd_orch_adopt(args):
    members = [_member_spec(s) for s in args.member]
    sessions, _ = harness.all_sessions()
    by_id = {s.session: s for s in sessions}
    for m in members:
        live = by_id.get(m["session"]) or next((s for s in sessions if s.handle == m["session"]), None)
        if live:
            m["session"], m["cwd"], m["harness"] = live.session, live.cwd, live.harness
        else:
            m["harness"], m["cwd"] = seat.locate(m["session"])
            # The last seat may have been in a worktree swept after the orchestration ended.
            if not m["cwd"] or not os.path.isdir(m["cwd"]):
                folder = projects.where(m["project"])
                m["cwd"] = str(folder) if folder else None
    o = orch_mod.adopt(args.title, args.description, members, parse_duration(args.max_wait))
    # The adopted lead never got a lead's kickoff: it gets the same entry point by mail.
    rec, _ = bus.send(o.lead, f"You lead: {o.title}", f"Your session now leads \"{o.title}\" ({o.id}) as {o.lead}, "
                      f"with {len(o.members) - 1} other member(s): see `orch_show`. {launch.LEAD_START}", orch=o.id)
    out(args, {"id": o.id, "members": list(o.members), "lead_brief": rec["seq"]},
        f"adopted {o.id}: {o.title}\n" + "\n".join(f"  {m.address} ({m.role}) session {m.session}"
                                                    for m in o.members.values())
        + f"\n  the lead was sent the orchestrate entry point as {rec['seq']}")


def cmd_orch_receive(args):
    o = intake.setup(args.intake, args.title, args.description, args.lead, args.member or [])
    out(args, {"id": o.id, "lead": o.lead},
        f"received {o.id}: {o.title}\n  lead {o.lead} launched to plan; it is queued for {addr.NAME}'s Start.\n"
        "  You are not in it: run `hq unbind` and end your turn.")


def cmd_orch_go(args):
    notes = intake.go(args.orch, addr.HUMAN)
    print(f"started {args.orch}" + notes_text(notes))


# ----- Intake ---------------------------------------------------------------------


def cmd_intake_add(args):
    text = Path(args.file).read_text(encoding="utf-8") if args.file else sys.stdin.read()
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise HQError(f"intake add reads one JSON item, or a list of them: {exc}") from exc
    mode = "seed" if args.seed else "dry" if args.dry_run else None
    results = [intake.add(r, mode) for r in (raw if isinstance(raw, list) else [raw])]
    out(args, results, "\n".join(f"{r['key']}: {r['status']}" + notes_text(r["notes"]) for r in results))


def cmd_intake_show(args):
    item = intake.load(args.key)
    if args.json:
        print(json.dumps(item, indent=1, ensure_ascii=False))
        return
    print(f"{item['title']}\n{item['source']} {item['kind']} {item['ref']}  {item.get('url') or ''}\n"
          f"project named: {item.get('project') or '(none)'}\n\nmeta: {json.dumps(item['meta'], indent=1, ensure_ascii=False)}"
          f"\n\n{item['body']}")


def cmd_intake_list(args):
    known = intake.index(core.events())
    rows = [{"key": k, **v} for k, v in known.items() if args.all or v["mode"] == "live"]
    out(args, rows, "\n".join(f"{r['key']:<32} {r['mode']:<5} {r.get('orch') or '-':<28} {r['summary']['title']}"
                               for r in rows) or "Nothing received yet." + ("" if args.all else " --all includes seeded."))


def cmd_intake_receive(args):
    r = intake.receive(args.key)
    print(f"{r['key']}: {r['status']}" + notes_text(r["notes"]))


def cmd_listen(args):
    mode = "seed" if args.seed else "dry" if args.dry_run else "live"
    every = parse_duration(args.every)
    sources = args.source or config.get("intake.sources")
    while True:
        for name, said in intake.listen_once(sources, mode, args.model).items():
            print(f"[{core.iso(core.now())}] {name} ({mode}): {said[-600:]}", flush=True)
        if args.once or mode != "live":
            return
        time.sleep(every)


def cmd_orch_stop(args):
    print("\n".join(verbs.stop_member(args.address, args.orch, summary=args.summary or "")))


def cmd_orch_remove(args):
    print("\n".join(verbs.remove_member(args.address, args.orch, summary=args.summary or "")))


def cmd_orch_end(args):
    o, notes = verbs.end(args.summary, args.orch)
    print(f"ended {o.id}: {o.title}{notes_text(notes)}")


def cmd_orch_search(args):
    data = search.search(args.query, project=args.project, health=args.health,
                         since=args.since, until=args.until, limit=args.limit)
    lines = []
    for hit in data["results"]:
        lines.append(f"{hit['title']}  [{hit['id']}]  {hit['health'].upper()}  {hit['started'][:10]}  {hit['lead']}")
        if hit["snippet"] != hit["title"]:
            lines.append(f"  {hit['snippet']}")
    if len(data["results"]) < data["total"]:
        lines.append(f"Showing {len(data['results'])} of {data['total']} matches.")
    out(args, data, "\n".join(lines) or "No matching orchestrations.")


def cmd_orch_show(args):
    me = addr.whoami()
    oid = args.orch or (orch_mod.require(me).id)
    snap = state.snapshot()
    if oid not in snap.orchs:
        raise HQError(f"no orchestration {oid!r}.")
    data = state.orch_json(snap, snap.orchs[oid], core.now())
    if args.json:
        print(json.dumps(data, indent=1, ensure_ascii=False))
        return
    print(fmt_orch(data))
    print("\nTimeline:")
    for e in snap.events:
        if e.get("orch") == oid:
            print(bus.fmt_line(e))


def fmt_orch(o: dict) -> str:
    quiet = fmt_duration(o["quiet_seconds"])
    lines = [f"{o['title']}  [{o['id']}]  {o['health'].upper()}  {o['progress']}%  · quiet {quiet}",
             f"  {o['description']}"]
    if o["note"]:
        lines.append(f"  note ({o['note_from']}): {o['note']}")
    for m in o["members"]:
        extra = (m["paused"] or {}).get("reason") or (m["done"] or {}).get("summary") or m["status"] or ""
        if m["done"] and m["address"] != o["lead"]:
            extra += f" (lead check: {m.get('verification') or 'pending'})"
        pct = "done" if m["done"] else "–" if m["progress"] is None else f"{m['progress']}%"
        lines.append(f"  - {m['address']:<40} {state.LABELS.get(m['state'], m['state']):<11} {m['role']:<8} {pct:>4}  {extra}")
    for a in o["asks"]:
        lines.append(f"  ? [{a['id']}] {a['from']}{' (blocking)' if a['blocking'] else ''}: {a['question']}"
                     + (f"  choices: {' / '.join(a['choices'])}" if a["choices"] else ""))
    return "\n".join(lines)


def cmd_orchs(args):
    data = state.state(include_finished=args.all)
    if args.json:
        print(json.dumps(data, indent=1, ensure_ascii=False))
        return
    if not data["orchestrations"]:
        print("No active orchestrations.")
    print("\n\n".join(fmt_orch(o) for o in data["orchestrations"]))
    if args.all and data["finished"]:
        print("\nFinished:")
        for f in data["finished"]:
            print(f"  {f['title']}  [{f['id']}]  ended {f['ended']}: {f['summary']}")
    a = data["awake"]
    if a["awake"] or a["wakes"] or a["lid_mode"] or a.get("problem"):
        print("\n" + fmt_awake(a))
    for err in data["errors"]:
        print(f"\n(could not list sessions: {err})")


def cmd_state(args):
    print(json.dumps(state.state(include_finished=True), indent=1, ensure_ascii=False))


def cmd_color(args):
    if args.auto and args.bg:
        raise HQError("--auto goes back to the palette color; give a color or --auto, not both.")
    if args.bg or args.auto:
        c = projects.set_color(args.project, None if args.auto else args.bg, args.fg)
    else:
        c = projects.color(args.project)
    out(args, {"repo": args.project, "bg": c["bg"], "fg": c["fg"]},
        f"{args.project}: {c['bg']} with {c['fg']} text ({projects.contrast(c['bg'], c['fg']):.1f}:1)")


def cmd_where(args):
    found = projects.where(args.project)
    if not found:
        raise HQError(f"no folder found for {args.project}: no agent has worked in it and no projects.root "
                      f"holds it. Pass the folder yourself (--cwd).")
    print(found)


def cmd_sessions(args):
    sessions, errors = harness.all_sessions()
    if args.json:
        print(json.dumps([s.to_json() for s in sessions], indent=1, ensure_ascii=False))
        return
    for s in sessions:
        print(f"{s.session}  {s.harness:<7} {state.LABELS.get(s.state, s.state):<10} {s.kind:<11} {s.name}  ({s.cwd})")
        prompt = harness.first_prompt(s)
        if prompt:
            print(f"    “{prompt[:110]}{'…' if len(prompt) > 110 else ''}”")
    for h, e in errors.items():
        print(f"(could not list {h} sessions: {e})")


# ----- Agent verbs ---------------------------------------------------------------


def cmd_progress(args):
    o = verbs.progress(args.pct, args.note)
    print(f"you: {args.pct}%; {o.id}: {o.progress}% (the average of its {len(o.members)} members)")


def cmd_status(args):
    verbs.status(args.note)
    print("status set")


def cmd_ask(args):
    rec, notes, others = verbs.ask(args.question, args.blocking, args.choice or [], args.to, args.supersedes or [])
    seq = rec["seq"]
    how = harness.wait_refusal(addr.whoami().harness) or "wait with `hq wait`."
    print(f"asked {seq} → {rec['to']}{' (blocking)' if args.blocking else ''}. "
          f"The answer arrives as a message: {how}{notes_text(notes)}")
    if args.supersedes:
        print(f"withdrew {', '.join(map(str, args.supersedes))}: superseded by {seq}.")
    print(f"\nCheck that ask {seq} does not collide with an ask already open. If it supersedes a previous ask "
          f"(a follow-up, a rewording, the same question again, or the one hq filed from your last message), "
          f"close and delete that one now: `hq withdraw <id> --by {seq}` (the `withdraw` tool). An answer reaches "
          f"only the ask it answers, so a superseded ask left open stays on the list forever.")
    print("Your other open asks:" if others else "Your other open asks: none.")
    for a in others:
        print(f"  [{a['seq']}] → {a.get('to', addr.HUMAN)}"
              + (" · filed by hq from your last message" if a.get("auto") else "") + f": {a['question'][:140]}")
    return rec


def cmd_withdraw(args):
    closed = verbs.withdraw(args.ask, args.by)
    print(f"withdrew {', '.join(map(str, closed))}" + (f": superseded by {args.by}" if args.by else "")
          + ". Closed and off every open list; nobody was messaged or woken.")


def fmt_ask(a: dict) -> str:
    return (f"[{a['id']}] {a['from']} → {a['to']}{' BLOCKING' if a['blocking'] else ''}"
            f"{' in ' + a['orch'] if a['orch'] else ''} ({a['ts']})"
            + (" · filed by hq from its last message" if a.get("auto") else "") + f"\n    {a['question']}"
            + (f"\n    choices: {' / '.join(a['choices'])}" if a["choices"] else ""))


def cmd_asks_wait(args):
    """Block until something new waits on the human; print it and the --since for the next call."""
    max_seconds = parse_duration(args.max)
    interval = float(args.interval)
    started = time.monotonic()
    since = args.since
    while True:
        events = core.events()
        latest = max((e["seq"] for e in events), default=0)
        if since is None:
            since = latest
        found = state.new_for_human(events, since, args.blocking)
        if found or time.monotonic() - started >= max_seconds:
            break
        time.sleep(interval)
    if args.json:
        print(json.dumps({"items": found, "since": latest}, indent=1, ensure_ascii=False))
    elif found:
        print(f"[asks] {len(found)} new for {addr.HUMAN}:\n")
        for item in found:
            print(fmt_ask(item) if item["type"] == "ask" else
                  f"[{item['id']}] {item['from']} PAUSED on {addr.HUMAN} in {item['orch']} ({item['ts']})\n"
                  f"    {item['reason']}")
    else:
        print(f"[asks] nothing new for {addr.HUMAN} in {fmt_duration(max_seconds)}.")
    if not args.json:
        print(f"\nNext: hq asks --wait --since {latest}" + (" --blocking" if args.blocking else ""))
    if not found:
        sys.exit(2)


def cmd_asks(args):
    if args.wait:
        cmd_asks_wait(args)
        return
    if args.since is not None:
        raise HQError("--since goes with --wait.")
    sweep.hanging()                       # a member left hanging with no ask gets one, so this list is accurate
    asks = [a for a in state.state()["asks"] if not args.blocking or a["blocking"]]
    if args.json:
        print(json.dumps(asks, indent=1, ensure_ascii=False))
        return
    if not asks:
        print("No open questions." if not args.blocking else "Nothing is blocked on you.")
    for a in asks:
        print(fmt_ask(a))


def cmd_answer(args):
    rec, notes = verbs.answer(args.ask, args.text)
    print(f"answered {args.ask} as {rec['from']} → {rec['to']} (message {rec['seq']}){notes_text(notes)}")


def cmd_dismiss(args):
    rec, notes = verbs.dismiss(args.ask, args.note or "")
    print(f"dismissed {args.ask}; told {rec['to']} to go on without an answer (message {rec['seq']}){notes_text(notes)}")


def cmd_pause(args):
    o = verbs.pause(args.reason, args.on)
    me = addr.whoami()
    print(f"paused in {o.id}. End your turn now: mail to {me.address} resumes this session, "
          "and so does `hq wake`.")


def cmd_done(args):
    o, ended, tidy = verbs.done(args.summary, args.force, args.result)
    print((f"{o.id} finished at 100%." if ended else f"stood down from {o.id}.") + (f"\n{tidy}" if tidy else ""))


def cmd_review_pass(args):
    review.approve(args.note)
    print("review passed and recorded; this review is finished.")


def cmd_review_fix(args):
    findings = Path(args.file).read_text(encoding="utf-8") if args.file else args.findings
    _, outcome = review.request_fix(findings or "", args.severity)
    print(f"{outcome} This review is finished.")


def cmd_review_launch(args):
    try:
        rid = review.launch_review(args.orch, args.address)
    except HQError:
        # The detached launcher has no agent identity. Keep the notice with the work it reviewed.
        retry = shlex.join(["hq", "review-launch", args.orch, args.address])
        question = (f"Automatic review of {args.address} could not start. Check the lead harness and "
                    f"logs/review.log, then run `{retry}`. Dismiss this notice when resolved.")
        core.append({"kind": "ask", "from": addr.HQ, "to": addr.HUMAN, "orch": args.orch,
                     "question": question, "choices": [], "blocking": False})
        raise
    print(f"started {rid} to review {args.address}" if rid else f"{args.address} shipped no code: no review")


def cmd_wake(args):
    print("\n".join(verbs.wake(args.target)))


def cmd_wait(args):
    me = addr.whoami()
    refusal = harness.wait_refusal(me.harness)
    if refusal:
        print(f"[wait] not waiting: {refusal}")
        return
    o = orch_mod.of(me)
    max_seconds = parse_duration(args.max) if args.max else (o.max_wait if o else 3600.0)
    mail = bus.wait(max_seconds, float(args.interval))
    if mail:
        print(f"[wait] {len(mail)} new for {me.address}:\n")
        _print_messages(mail)
        return
    if bus.stood_down(me, core.events()):
        print(f"[wait] {me.address} is stood down: nothing more to wait for.")
        return
    print(f"[wait] max wait reached: nothing for {me.address} in {fmt_duration(max_seconds)}. "
          "If you are waiting on another agent, pause with "
          f"`hq pause \"no reply from <who> in {fmt_duration(max_seconds)}\" --on <who>`. {core.REPORT}")
    sys.exit(2)


def fmt_awake(s: dict) -> str:
    lines = [f"Mac awake until {s['until']}" if s["awake"] else "Mac not held awake."]
    lines += [f"  {l['address']}: {l['reason']} (until {l['until']})" for l in s["leases"]]
    lines += [f"  wake at {w['at']} for {w['minutes']}m: {w['address']}: {w['reason']}" for w in s["wakes"]]
    lines.append("Lid mode on: the lid can close." if s["lid_mode"] else
                 "Lid mode off" + (f" ({s['lid_off_why']})." if s.get("lid_off_why") else "."))
    if s.get("problem"):
        lines.append(f"Problem: {s['problem']}")
    return "\n".join(lines)


def cmd_awake(args):
    if args.status or (args.duration is None and not args.release):
        s = awake.status()
        out(args, s, fmt_awake(s))
        return
    me = addr.whoami()
    if args.release:
        print("released" if awake.release(me.address) else f"{me.address} held nothing")
        return
    if not args.reason:
        raise HQError("say why: hq awake 30m \"waiting on the voice worker deploy\"")
    seconds = parse_duration(args.duration)
    capped = " (capped at 60m; ask again to extend)" if seconds > awake.MAX_SECONDS else ""
    if args.at:
        when = awake.parse_at(args.at)
        awake.schedule(me.address, when, seconds, args.reason, me.session, me.harness, me.cwd)
        print(f"the Mac wakes at {core.iso(when)} and stays awake {fmt_duration(min(seconds, awake.MAX_SECONDS))}"
              f"{capped}; this session is rung then. With the lid closed it fires only in lid mode.")
        return
    s = awake.request(me.address, seconds, args.reason)
    print(f"Mac held awake until {s['until']}{capped}")


def typed_at_a_terminal() -> bool:
    """A person typing in a terminal. Agents run commands with no terminal attached."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def cmd_lid(args):
    if args.mode == "on" and not typed_at_a_terminal():
        # The fingerprint dialog is the lock; this only keeps agents from raising it on the person's screen.
        raise HQError(f"lid mode is {addr.NAME}'s switch, turned on from the cockpit or by typing `hq lid on` "
                      "in a terminal, with a fingerprint. Agents may turn it off.")
    s = awake.set_lid(args.mode == "on", addr.HUMAN if args.mode == "on" else addr.whoami().address)
    print(fmt_awake(s).splitlines()[-1] if not s.get("problem") else fmt_awake(s))


def cmd_admin_grant(args):
    if args.show:
        print(mac.grant_text(), end="")
        return
    print(f"Installing {mac.SUDOERS}, which lets hq run only these:\n{mac.grant_text()}")
    mac.install_grant()
    print("done: hq can now schedule wakes and turn lid mode off. Turning it on always asks you.")


def cmd_service(args):
    names = [args.job] if args.job else None
    if args.action == "status":
        rows = service.status(names)
        lines = []
        for r in rows:
            state = (f"running (pid {r['pid']})" if r["running"] else "on, waiting" if r["on"] else "off")
            plan = (f"every {fmt_duration(r['every'])}" if r["every"] else "kept alive")
            plan += ", at login" if r["at_login"] else ", not at login"
            last = f", last exit {r['last_exit']}" if r["on"] and r["last_exit"] else ""
            lines.append(f"{r['job']:<7} {state}{last}  ·  {plan}  ·  log {r['log']}")
        out(args, rows, "\n".join(lines))
        return
    if not args.job:
        raise HQError(f"name the job: {', '.join(service.jobs())}.")
    if args.action == "start":
        service.start(args.job)
        print(f"{args.job}: started")
    elif args.action == "stop":
        service.stop(args.job)
        print(f"{args.job}: stopped; it stays down until it is started again")
    else:
        service.restart(args.job)
        print(f"{args.job}: restarted")


def cmd_setup(args):
    from . import setup
    notes = setup.remove() if args.remove else setup.setup(args.yes, args.link, args.force, args.config_only)
    print("\n".join(notes))


def cmd_update(args):
    from . import setup
    setup.update(args.ref)


def cmd_doctor(args):
    from . import setup
    rows = setup.doctor()
    mark = {"ok": "ok  ", "warn": "WARN", "fail": "FAIL"}
    out(args, rows, "\n".join(f"{mark[r['status']]}  {r['check']}: {r['detail']}" + (f"\n        fix: {r['fix']}"
                                                                                  if r["fix"] else "") for r in rows))
    if any(r["status"] == "fail" for r in rows):
        sys.exit(1)


def cmd_mcp(args):
    if args.http:
        from . import remote
        remote.serve(args.port)
        return
    from . import mcp
    mcp.serve()


def cmd_awake_holder(args):
    awake.run_holder()


# ----- Parser ---------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hq", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"hq {__version__}")
    sub = p.add_subparsers(dest="command", metavar="<command>")

    def cmd(parent, name, fn, help, json_flag=False):
        sp = parent.add_parser(name, help=help, description=help)
        sp.set_defaults(fn=fn)
        if json_flag:
            sp.add_argument("--json", action="store_true", help="machine-readable output")
        return sp

    cmd(sub, "whoami", cmd_whoami, "print your address and where it came from", True)
    sp = cmd(sub, "bind", cmd_bind, "bind this session (or worktree) to project/<task>")
    sp.add_argument("task")
    cmd(sub, "unbind", cmd_unbind, "drop your binding; you speak as the bare project again")

    msg = sub.add_parser("msg", help="the message bus").add_subparsers(dest="msg", metavar="<msg command>")

    def body_args(sp):
        sp.add_argument("body_arg", nargs="?", metavar="body")
        sp.add_argument("--body")
        sp.add_argument("--file", help="read the body from a file")
        sp.add_argument("--attach", action="append", metavar="PATH",
                        help="a file to show with the message (HTML page or diagram, PDF, image, video, audio); "
                             "copied when sent; repeat for more")

    sp = cmd(msg, "send", cmd_msg_send, "send to project/task, @orch, a bare project (new work), all, or "
             f"{addr.HUMAN}; body as an argument, --body, --file or stdin")
    sp.add_argument("to")
    sp.add_argument("title")
    body_args(sp)
    sp.add_argument("--task", help="the task of new work sent to a bare project (default: yours, else from the title)")
    sp.add_argument("--reply-to", type=int, metavar="SEQ")
    sp = cmd(msg, "reply", cmd_msg_reply, "reply to a message; it goes to the sender's full address")
    sp.add_argument("seq", type=int)
    sp.add_argument("title")
    body_args(sp)
    sp = cmd(msg, "read", cmd_msg_read, "print your unread messages (or the given seqs) and mark them read", True)
    sp.add_argument("seqs", nargs="*", type=int)
    sp = cmd(msg, "peek", cmd_msg_peek, "print messages without marking them read")
    sp.add_argument("seqs", nargs="+", type=int)
    sp = cmd(msg, "inbox", cmd_msg_inbox, "list your unread messages; --all for every event", True)
    sp.add_argument("--all", action="store_true")
    sp.add_argument("--last", type=int)
    sp = cmd(msg, "claim", cmd_msg_claim, "take new work sent to your bare project; binds you to its task")
    sp.add_argument("seq", type=int)

    orch = sub.add_parser("orch", help="start, add to, adopt, show and end orchestrations").add_subparsers(
        dest="orch_cmd", metavar="<orch command>")
    sp = cmd(orch, "start", cmd_orch_start, "start an orchestration for a request from the person or an agent: "
             "you lead it (one agent is fine), or --lead <project> launches a new lead there "
             "(Astra or Opus by default; --model overrides) and "
             "you need not be in it. Set the outcome and why it matters, the scope, who decides what across "
             "projects, and the evidence of success; the lead staffs the smallest capable team and verifies the "
             "work itself (orchestrate skill)", True)
    sp.add_argument("--title", required=True)
    sp.add_argument("--description", required=True)
    sp.add_argument("--max-wait", default="1h", help="how long a member waits on another before pausing (default 1h)")
    sp.add_argument("--lead", help="the lead's project: launches a new session there to lead, in the cockpit. "
                    "Leave out to lead it yourself")
    sp.add_argument("--member", action="append", help="with --lead: another project it needs; the lead adds and "
                    "briefs it")
    sp.add_argument("--cwd", help="with --lead: the lead project's folder, when hq can't find it")
    sp.add_argument("--brief", help="with --lead: the lead's first message (the request, and what you know)")
    sp.add_argument("--brief-file")
    sp.add_argument("--model", help=f"with --lead. Defaults: {models.DEFAULTS_HELP}. Other harnesses require a model. "
                    + models.MODEL_HELP)
    sp.add_argument("--harness", choices=harness.names(), help="with --lead; default: harnesses.default in config.toml")
    sp.add_argument("--permission-mode", choices=["manual", "acceptEdits", "auto", "bypassPermissions", "plan"],
                    help="with --lead; default: the harness's own setting")
    sp = cmd(orch, "add", cmd_orch_add, "add a member; --launch starts its session with the kickoff. At setup or "
             "later, first reassess what remains and whether a member already covers it. Right-size the worker "
             "to the task's risk, cost and how you will verify it (worker-selection skill). Brief the outcome, its "
             "part, boundaries, the evidence you will check and the facts it needs, and invite its pushback: it "
             "knows its repo best")
    sp.add_argument("project")
    sp.add_argument("--role", default="member")
    sp.add_argument("--orch", help="default: the orchestration you are in")
    sp.add_argument("--name", help="a second agent from the same project needs a short name (review); hq makes "
                    "its address project/<orch id>.<name>")
    sp.add_argument("--harness", choices=harness.names(), help="default: harnesses.default in config.toml")
    sp.add_argument("--session", help="an existing session to seat as this member (the same as `hq orch seat`)")
    sp.add_argument("--cwd", help="the folder the member works in")
    sp.add_argument("--brief", help="sent to the member as its first message")
    sp.add_argument("--brief-file")
    sp.add_argument("--launch", action="store_true")
    sp.add_argument("--model", help="with --launch. Omit for the harness setting. " + models.MODEL_HELP)
    sp.add_argument("--task-type", choices=outcomes.TASKS, help="worker task category")
    sp.add_argument("--rationale", choices=outcomes.REASONS, help="why this worker fits")
    sp.add_argument("--no-worktree", action="store_true",
                    help="launch in --cwd itself instead of a new git worktree (the default in a repo)")
    sp.add_argument("--permission-mode", choices=["manual", "acceptEdits", "auto", "bypassPermissions", "plan"],
                    help="default: the harness's own setting")
    sp = cmd(orch, "verify", cmd_orch_verify, "lead only: record your own check of a finished worker's output")
    sp.add_argument("address", help="the worker's full address")
    sp.add_argument("--verdict", required=True, choices=outcomes.VERDICTS)
    sp = cmd(orch, "seat", cmd_orch_seat, "put an existing session into an orchestration, yourself included, as a "
             "new member or in place of one (--replace; the old session is stopped). A Terminal session moves to "
             "the cockpit once the person types /exit there. Replacing one is a reassignment: reassess with "
             "worker-selection and brief it with the current state", True)
    sp.add_argument("session", help="its id, handle or id prefix (`hq sessions`)")
    sp.add_argument("--orch", help="default: the orchestration you are in")
    sp.add_argument("--project", help="default: the project of the session's folder")
    sp.add_argument("--name", help="a short name for a second agent from the same project (review)")
    sp.add_argument("--replace", metavar="ADDRESS", help="the member it takes over from")
    sp.add_argument("--role", default="member")
    sp = cmd(orch, "transfer", cmd_orch_transfer, "continue a member in a fresh session with the previous "
             "transcript, keeping its address and worktree. Stops the old background session. A reassignment: "
             "re-pick harness and model with worker-selection", True)
    sp.add_argument("address", help="the member's full address")
    sp.add_argument("--orch", help="default: your orchestration")
    sp.add_argument("--harness", choices=harness.names(), help="destination provider, default: current provider")
    sp.add_argument("--model", help=f"destination model. Omit to keep the model within the same harness. "
                    f"Lead defaults: {models.DEFAULTS_HELP}. " + models.MODEL_HELP)
    sp.add_argument("--session", help="only transfer if this is still the previous session id")
    sp = cmd(orch, "adopt", cmd_orch_adopt, "record sessions that already exist as one orchestration", True)
    sp.add_argument("--title", required=True)
    sp.add_argument("--description", required=True)
    sp.add_argument("--member", action="append", required=True,
                    help="project=SESSION_ID[:role[:name]]; role lead marks the lead (default: the first); name only "
                         "for a second agent from one project")
    sp.add_argument("--max-wait", default="1h")
    sp = cmd(orch, "end", cmd_orch_end, "end an orchestration")
    sp.add_argument("summary")
    sp.add_argument("--orch")
    sp = cmd(orch, "stop", cmd_orch_stop, "the lead halts a member and it stays halted: its session is stopped "
             "and it is stood down, so no message or wake resumes it")
    sp.add_argument("address", help="the member's address (`hq orch show`)")
    sp.add_argument("--orch", help="default: the active orchestration it is in")
    sp.add_argument("--summary", help="why, for its card (default: stopped by <you>)")
    sp = cmd(orch, "remove", cmd_orch_remove, "the lead takes a member out of the orchestration: it is stopped "
             "(as `orch stop` does) and leaves the member list, the gauge and @orch mail; the timeline keeps its work")
    sp.add_argument("address", help="the member's address (`hq orch show`)")
    sp.add_argument("--orch", help="default: the active orchestration it is in")
    sp.add_argument("--summary", help="why, for the timeline (default: removed by <you>)")
    sp = cmd(orch, "search", cmd_orch_search, "find orchestrations, including finished ones, by BM25 keyword "
             "search of titles, descriptions, notes and timeline messages", True)
    sp.add_argument("query", help="one or more keywords, matching any word. Quote multiple words in the shell")
    sp.add_argument("--project", help="lead or member project")
    sp.add_argument("--health", choices=["active", "needs you", "paused", "stalled", "received", "finished"],
                    help="current cockpit health")
    sp.add_argument("--since", help="started on or after this UTC date (YYYY-MM-DD)")
    sp.add_argument("--until", help="started on or before this UTC date (YYYY-MM-DD)")
    sp.add_argument("--limit", type=int, default=10, help="maximum results, 1 to 50 (default 10)")
    sp = cmd(orch, "show", cmd_orch_show, "one orchestration with its timeline", True)
    sp.add_argument("orch", nargs="?")
    sp = cmd(orch, "receive", cmd_orch_receive, "intake items only (tickets, PRs, posts): set up a received "
             "orchestration and launch its lead to plan; you need not join. A request from the person or an "
             "agent uses `hq orch start --lead <project>`", True)
    sp.add_argument("--intake", required=True, help="the item's key, source:ref")
    sp.add_argument("--title", required=True)
    sp.add_argument("--description", required=True)
    sp.add_argument("--lead", required=True, help="the lead's project (a repo)")
    sp.add_argument("--member", action="append", help="another project it needs; the lead adds and briefs it")
    sp = cmd(orch, "go", cmd_orch_go, f"{addr.NAME}'s Start on a received orchestration: wakes its agents to do the work")
    sp.add_argument("orch")

    ik = sub.add_parser("intake", help="work from outside (tickets, PRs, channel posts) becoming received "
                        "orchestrations").add_subparsers(dest="intake_cmd", metavar="<intake command>")
    sp = cmd(ik, "add", cmd_intake_add, "a listener hands in an item as JSON on stdin (or --file): {source, kind, "
             "ref, url, title, body, meta, project}; a list is fine", True)
    sp.add_argument("--file")
    sp.add_argument("--seed", action="store_true", help="record as already seen; launch nothing")
    sp.add_argument("--dry-run", action="store_true", help="print what would happen; record nothing")
    sp = cmd(ik, "show", cmd_intake_show, "an item's raw text and metadata", True)
    sp.add_argument("key")
    sp = cmd(ik, "list", cmd_intake_list, "items received (--all includes seeded ones)", True)
    sp.add_argument("--all", action="store_true")
    sp = cmd(ik, "receive", cmd_intake_receive, "bring in a seeded item by hand")
    sp.add_argument("key")
    sp = cmd(sub, "listen", cmd_listen, "run the listeners (hq/listeners/*.md) every 15 minutes; --once for one pass. "
             "In the background: `hq service start listen`")
    sp.add_argument("--source", action="append", help="only this listener; repeat for more (default: "
                    "intake.sources in ~/.hq/config.toml, else every listener)")
    sp.add_argument("--every", default="15m")
    sp.add_argument("--once", action="store_true")
    sp.add_argument("--seed", action="store_true", help="one pass recording everything as already seen (a new "
                    "listener's first run)")
    sp.add_argument("--dry-run", action="store_true", help="one pass that prints the items and records nothing")
    sp.add_argument("--model", default="haiku")

    sp = cmd(sub, "orchs", cmd_orchs, "every active orchestration: progress, members, questions", True)
    sp.add_argument("--all", action="store_true", help="include finished ones")
    cmd(sub, "state", cmd_state, "the full state as JSON (what the cockpit reads)")
    cmd(sub, "sessions", cmd_sessions, "every live agent session on this Mac", True)
    sp = cmd(sub, "color", cmd_color, "a repo's colors in the cockpit: show them, set them (`hq color web "
             "'#16324f'`; text picks itself unless --fg), or --auto for its palette color again", True)
    sp.add_argument("project", help="the repo's name")
    sp.add_argument("bg", nargs="?", help="background as #rrggbb")
    sp.add_argument("--fg", help="text color as #rrggbb (default: near-white or near-black, whichever reads)")
    sp.add_argument("--auto", action="store_true", help="drop the color set here; back to its palette color")
    sp = cmd(sub, "where", cmd_where, "the folder of a repo, by name: where agents last worked in it (or in "
             "projects.root)")
    sp.add_argument("project", help="the repo's name")
    sp = cmd(sub, "bring", cmd_bring, "move a session open in a Terminal tab into the cockpit: the person types "
             "/exit there and it continues in the background")
    sp.add_argument("session", help="its id, handle or id prefix")
    sp.add_argument("--cancel", action="store_true", help="stop waiting for it")
    sp = cmd(sub, "transcript", cmd_transcript, "locate a previous thread by full id and show how to read it", True)
    sp.add_argument("session")
    sp.add_argument("--harness", choices=harness.names(), help="source provider, otherwise detected")
    sp = cmd(sub, "resume", cmd_resume, "continue a stopped session in the background, checked first (never "
             "`claude --bg --resume` by hand: a running session would be copied)")
    sp.add_argument("session", help="its id, handle or id prefix")
    sp.add_argument("prompt", nargs="?", help="what to tell it")
    sp.add_argument("--cwd", help="default: the folder it last ran in")
    sp.add_argument("--harness", choices=harness.names(), help="source provider, otherwise detected")

    sp = cmd(sub, "progress", cmd_progress, "your own progress (0-100; it may go down); the orchestration's is the members' average")
    sp.add_argument("pct", type=int)
    sp.add_argument("note")
    sp = cmd(sub, "status", cmd_status, "the one line on your card")
    sp.add_argument("note")
    sp = cmd(sub, "ask", cmd_ask, f"ask a question (of {addr.HUMAN} unless --to); --blocking when you cannot go on. "
             "If you end your turn with an open question for the person, file it with ask first (blocking if you "
             "cannot go on); never just go quiet. Before asking, check your own open asks (`hq asks`): if this one "
             "supersedes a previous one (a follow-up, a rewording, the same question again, or the one hq filed "
             "from your last message), pass --supersedes <its id> so the old ask is closed and deleted; never "
             "leave a superseded ask open")
    sp.add_argument("question")
    sp.add_argument("--blocking", action="store_true")
    sp.add_argument("--choice", action="append", help="a suggested answer; repeat for more")
    sp.add_argument("--to")
    sp.add_argument("--supersedes", type=int, action="append", help="a previous ask of yours this one replaces: "
                    "it is closed and deleted once this one is filed; repeat for more")
    sp = cmd(sub, "withdraw", cmd_withdraw, "close and delete your own open asks, as when a newer ask supersedes "
             "them (--by <its id>); nobody is messaged or woken")
    sp.add_argument("ask", type=int, nargs="+")
    sp.add_argument("--by", type=int, help="the newer ask that supersedes them")
    sp = cmd(sub, "asks", cmd_asks, "open questions; --blocking for what is waiting on you. --wait blocks until "
             "something new waits on you (exit 0) or max wait passes (exit 2); run it in the background", True)
    sp.add_argument("--blocking", action="store_true")
    sp.add_argument("--wait", action="store_true", help="wait for a new question to you or an agent paused on you")
    sp.add_argument("--since", type=int, help="with --wait: only what came after this seq (each result prints "
                    "the next one); default: from now")
    sp.add_argument("--max", default="1h", help="with --wait: give up after this long (default 1h)")
    sp.add_argument("--interval", default="5", help="with --wait: seconds between checks")
    sp = cmd(sub, "answer", cmd_answer, "answer a question; it reaches the asker and wakes it")
    sp.add_argument("ask", type=int)
    sp.add_argument("text")
    sp = cmd(sub, "dismiss", cmd_dismiss, "close a question without answering it; the asker is told to go on without "
             "an answer, and woken")
    sp.add_argument("ask", type=int)
    sp.add_argument("--note", help="why, if it helps the asker")
    sp = cmd(sub, "pause", cmd_pause, "pause with a reason; mail to you or `hq wake` resumes you")
    sp.add_argument("reason")
    sp.add_argument("--on", help=f"who you are waiting on ({addr.HUMAN} or an address)")
    sp = cmd(sub, "done", cmd_done, "stand down; the lead's done ends the orchestration")
    sp.add_argument("summary")
    sp.add_argument("--result", choices=outcomes.RESULTS, default="unverified", help="worker-reported outcome")
    sp.add_argument("--force", action="store_true", help="lead only: end although members are still working")
    rv = sub.add_parser("review", help="a reviewer's verdict on shipped code (hq starts reviewers at done)") \
        .add_subparsers(dest="review", metavar="<review command>")
    sp = cmd(rv, "pass", cmd_review_pass, "reviewer only: nothing to fix; records the pass and ends the review")
    sp.add_argument("note", help="one line on what you checked (nits and style go here)")
    sp = cmd(rv, "fix", cmd_review_fix, "reviewer only: something to fix; high starts a fix orchestration (or joins "
             "the open one) that waits for the person's go, low is a note to the lead; either ends the review")
    sp.add_argument("findings", nargs="?", help="each finding: file:line, what goes wrong, the fix")
    sp.add_argument("--severity", choices=review.SEVERITIES, default="high",
                    help="high: breaks or risks production behaviour, security, data, a contract or a deploy; "
                    "low: tests or a harness only, an unmerged or undeployed branch, housekeeping (default: high)")
    sp.add_argument("--file", help="read the findings from a file")
    sp = cmd(sub, "review-launch", cmd_review_launch, "hq runs this itself at done: start the reviewer for what a "
             "member shipped")
    sp.add_argument("orch")
    sp.add_argument("address")
    sp = cmd(sub, "wake", cmd_wake, "resume stopped or paused members of an orchestration, or one address")
    sp.add_argument("target")
    sp = cmd(sub, "wait", cmd_wait, "block until mail arrives (exit 0) or max wait passes (exit 2); "
             "run it in the background")
    sp.add_argument("--max", help="default: your orchestration's max wait, else 1h")
    sp.add_argument("--interval", default="5", help="seconds between checks")
    sp = cmd(sub, "awake", cmd_awake, "hold the Mac awake: hq awake 30m \"<reason>\" (max 60m; ask again "
             "to extend); --at 14:30 to wake the Mac then; --release; --status", True)
    sp.add_argument("duration", nargs="?")
    sp.add_argument("reason", nargs="?")
    sp.add_argument("--at", help="wake the Mac then instead of now: 14:30, +2h, or 2026-12-20 07:00")
    sp.add_argument("--release", action="store_true", help="drop your hold and your timed wakes")
    sp.add_argument("--status", action="store_true")
    sp = cmd(sub, "lid", cmd_lid, "lid mode: while on, closing the lid does not stop the work. On takes "
             f"{addr.NAME}'s fingerprint each time; anyone may turn it off; it turns itself off after 10 minutes "
             "with no agent holding the Mac awake")
    sp.add_argument("mode", choices=["on", "off"])
    sp = cmd(sub, "admin-grant", cmd_admin_grant, "one-time: let hq schedule wakes and turn lid mode off "
             "(asks for your password; --show prints the grant). Turning lid mode on is never granted")
    sp.add_argument("--show", action="store_true")
    sp = cmd(sub, "service", cmd_service, "hq's background jobs, run by the OS rather than a terminal: "
             + "; ".join(f"{j.name}: {j.help}" for j in service.jobs().values()), True)
    sp.add_argument("action", choices=["start", "stop", "restart", "status"])
    sp.add_argument("job", nargs="?", choices=list(service.jobs()))
    sp = cmd(sub, "setup", cmd_setup, "put hq in place: ~/.hq, a starter config.toml, and hq's skills in each enabled "
             "agent CLI's skills folder. Safe to run again; --remove takes back everything it placed")
    sp.add_argument("--yes", action="store_true", help="take the defaults instead of asking")
    sp.add_argument("--link", action="store_true", help="link the skills instead of copying (a checkout you work on)")
    sp.add_argument("--force", action="store_true", help="replace skill folders hq did not place")
    sp.add_argument("--remove", action="store_true", help="stop hq's jobs and remove every file hq placed")
    sp.add_argument("--config-only", action="store_true",
                    help="only ~/.hq and the starter config (the hq plugin brings the skills)")
    sp = cmd(sub, "update", cmd_update, "update hq to the latest release (with the extras it has), then run setup again")
    sp.add_argument("--ref", help="a tag or branch instead of the latest release")
    cmd(sub, "doctor", cmd_doctor, "check hq's health: config, harnesses, skills, jobs, cockpit, intake; each "
        "failure says what fixes it (exit 1 on a failure)", True)
    sp = cmd(sub, "mcp", cmd_mcp, "serve hq's commands as MCP tools over stdio (an agent CLI starts it per session; "
             "`hq setup` registers it), or with --http over Streamable HTTP behind OAuth, for this Mac's owner only")
    sp.add_argument("--http", action="store_true", help="serve over HTTP on 127.0.0.1 (mcp.port); a tunnel puts it at "
                    "mcp.url, and its owner signs in at mcp.signin")
    sp.add_argument("--port", type=int, help="listen here instead of mcp.port")
    parts.add_commands(sub, cmd)
    holder = sub.add_parser("awake-holder")
    holder.set_defaults(fn=cmd_awake_holder)
    return p


def run(argv: list[str] | None = None, parser: argparse.ArgumentParser | None = None):
    """Run one command; returns what its function returned (a sent message's record, for the MCP)."""
    parser = parser or build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "fn", None):
        parser.print_help()
        return None
    try:
        return args.fn(args)
    except HQError as exc:
        print(f"hq: {exc}", file=sys.stderr)
        sys.exit(1)


def main(argv: list[str] | None = None) -> None:
    run(argv)
