"""What the person can do from the cockpit and by voice: one list, read by every surface (plans/ACTIONS.md).

An action with a CLI twin (`cli`) takes its arguments from that command's parser (their type, help, choices and
whether they are required), so the CLI, the MCP tools generated from it, the cockpit and voice cannot drift. An
argument is written out here only when the CLI has no such argument (`own`), and an action has no twin only when it
is the person's alone. `run` is the core function it calls as the person; the CLI calls the same one as an agent.

`kind` says which arguments name a thing: the cockpit fills in live choices for them, and voice turns them into the
names on screen. `voice` makes the action a voice function: its name and description as the model knows them, and
whether voice always asks before running it.
"""
from __future__ import annotations

import argparse
import functools
from dataclasses import dataclass, field
from typing import Any, Callable

from .core import HQError

# A thing an argument names, and how it is described wherever it shows (the cockpit fills in its live choices).
KINDS = {"orch": "The orchestration, by id", "member": "The agent, by address", "session": "The session, by id",
         "closed": "The closed session, by id", "ask": "The question", "project": "The project (a repo)"}


@dataclass
class Arg:
    name: str                          # what the cockpit and voice call it
    cli: str | None = None             # the twin's argument (its dest); None: the same name, when there is a twin
    kind: str | None = None            # a thing it names: one of KINDS
    own: dict | None = None            # {type, description} when the CLI has no such argument
    optional: bool | None = None       # None: as the CLI has it


@dataclass
class Voice:
    name: str                          # the function's name, as the model knows it
    description: str                   # its description, as the model knows it (changing it means a training round)


@dataclass
class Action:
    name: str
    title: str
    run: Callable[[dict], Any]         # runs as the person
    cli: tuple[str, ...] | None = None
    args: list[Arg] = field(default_factory=list)
    voice: Voice | None = None         # a voice function of its own
    spoken: bool = True                # voice may run it (through its own function or a trained one)
    ask_first: bool = False            # by voice it is offered ("Did you mean"), never run outright


@functools.cache                         # the CLI is fixed for the life of the process; a round asks for it per row
def _parsers() -> dict[tuple[str, ...], argparse.ArgumentParser]:
    from . import cli, mcp
    return mcp.commands(cli.build_parser())


def _from_cli(a: argparse.Action) -> dict:
    if isinstance(a, argparse._StoreTrueAction):
        kind = "boolean"
    elif isinstance(a, argparse._AppendAction) or a.nargs in ("*", "+"):
        kind = "array"
    elif a.type is int:
        kind = "integer"
    else:
        kind = "string"
    out = {"type": kind, "description": a.help or "",
           "optional": not (a.required or (not a.option_strings and a.nargs not in ("?", "*")))}
    if a.choices:
        out["enum"] = list(a.choices)
    return out


def schema(actions: list[Action] | None = None) -> list[dict]:
    """Each action as the page's command list takes it: {name, title, voice, args: [{name, type, description, ...}]}."""
    parsers = _parsers()
    out = []
    for act in actions if actions is not None else ACTIONS:
        cli_args = {}
        if act.cli:
            sub = parsers.get(act.cli)
            if sub is None:
                raise HQError(f"action {act.name}: no CLI command `hq {' '.join(act.cli)}`.")
            cli_args = {a.dest: a for a in sub._actions}
        args = []
        for g in act.args:
            if g.own is not None:
                spec = {"type": g.own["type"], "description": g.own.get("description", ""), "optional": False}
            else:
                dest = g.cli or g.name
                if dest not in cli_args:
                    raise HQError(f"action {act.name}: `hq {' '.join(act.cli or ())}` has no argument {dest!r}.")
                spec = _from_cli(cli_args[dest])
            if g.optional is not None:
                spec["optional"] = g.optional
            arg = {"name": g.name, **spec}
            if g.kind:
                arg["choices"], arg["description"] = g.kind, KINDS[g.kind]
            if not arg.pop("optional"):
                args.append(arg)
            else:
                args.append({**arg, "optional": True})
        out.append({"name": act.name, "title": act.title, "voice": act.spoken, "args": args})
    return out


def run(name: str, args: dict) -> Any:
    act = BY_NAME.get(name)
    if act is None:
        raise HQError(f"no action {name!r}.")
    return act.run(args)


# ----- The actions ---------------------------------------------------------------------------------------------

def _answer(a):
    from . import verbs
    rec, notes = verbs.answer(int(a["ask"]), str(a["text"]))
    return {"message": rec["seq"], "notes": notes}


def _dismiss(a):
    from . import verbs
    rec, notes = verbs.dismiss(int(a["ask"]), str(a.get("note") or ""))
    return {"message": rec["seq"], "notes": notes}


def _lid(a):
    from . import address as addr, awake
    return awake.set_lid(bool(a["on"]), addr.HUMAN)       # on raises the person's fingerprint dialog


def _sleep(a):
    from . import address as addr, awake
    return {"released": awake.release_all(addr.HUMAN)}


def _resume(a):
    from . import seat
    return {"resumed": seat.resume(a["session"], a.get("prompt"), a.get("cwd"), a.get("harness"))}


def _bring(a):
    from . import address as addr, seat
    return {"waiting": a["session"], "note": seat.bring(a["session"], by=addr.HUMAN)}


def _bring_cancel(a):
    from . import address as addr, seat
    seat.unbring(a["session"], by=addr.HUMAN)
    return {}


def _seat(a):
    from . import address as addr, seat
    o, m, notes = seat.seat(str(a["session"]), a["orch"], replace=a.get("replace") or None, by=addr.HUMAN)
    return {"orch": o.id, "member": m.address, "notes": notes}


def _orch_done(a):
    from . import human
    o, notes = human.orch_done(a["orch"], str(a.get("summary") or ""))
    return {"orch": o.id, "notes": notes}


def _orch_reopen(a):
    from . import human
    return {"orch": human.orch_reopen(a["orch"]).id}


def _go(a):
    from . import address as addr, intake
    return {"notes": intake.go(a["orch"], addr.HUMAN)}


def _message_leads(a):
    from . import address as addr, verbs
    sent, notes = verbs.message_leads(str(a.get("message") or ""), addr.HUMAN, str(a.get("title") or ""))
    return {"sent": sent, "notes": notes}


def _member_done(a):
    from . import human
    return {"notes": human.member_done(a["orch"], a["member"])[1]}


def _member_continue(a):
    from . import address as addr, seat
    live, notes = seat.continue_member(a["orch"], a["member"], addr.HUMAN, a.get("harness"), a.get("session"), a.get("model"))
    return {"session": live.session, "notes": notes}


def _member_stop(a):
    from . import address as addr, verbs
    return {"notes": verbs.stop_member(a["member"], a.get("orch"), by=addr.HUMAN)}


def _member_remove(a):
    from . import address as addr, verbs
    return {"notes": verbs.remove_member(a["member"], a.get("orch"), by=addr.HUMAN)}


def _session_stop(a):
    from . import human
    ids = a.get("sessions") or ([a["session"]] if a.get("session") else [])
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise HQError("sessions is a list of session ids.")
    return {"stopped": human.stop(ids)}


def _session_reopen(a):
    from . import human
    human.reopen_session(a["session"])
    return {"resumed": a["session"]}


def _track(a):
    from . import human
    o = human.track(a["session"])
    return {"orch": o.id, "lead": o.lead}


def _show(a):
    from . import harness, terminal
    sessions, _ = harness.all_sessions()
    live = next((s for s in sessions if s.session == a["session"]), None)
    if live is None or live.kind == "background":
        raise HQError("that session runs in the background: open it here.")
    note = terminal.show(live.handle)                       # an interactive session's handle is its pid
    return {"shown": a["session"], "notes": [note]}


def _start(a):
    from . import address as addr, launch, projects
    from .core import parse_duration
    known = {p["repo"]: p for p in projects.known()}
    if a.get("lead") not in known:
        raise HQError(f"pick a lead project from the list ({a.get('lead')!r} is not a repo hq has found).")
    o, live = launch.start_with_lead(
        str(a["title"]), str(a["description"]), known[a["lead"]],
        [known[r] for r in a.get("members", []) if r in known], addr.HUMAN,
        parse_duration(a.get("maxWait") or "1h"), a.get("harness") or None, a.get("permissionMode") or None,
        model=a.get("model"))
    return {"orch": o.id, "lead": o.lead, "session": live.session}


def _launch_worker(a):
    from . import address as addr, bus, harness, launch, models, orch, outcomes, projects
    cwd = next((p["path"] for p in projects.known() if p["repo"] == a["project"]), None)
    if not cwd or not a.get("orch") or not a.get("brief", "").strip():
        raise HQError("Choose a known project and give the worker a brief.")
    provider = a.get("harness") or harness.default()
    models.select(provider, a.get("model"), False)
    outcomes.check_tags(a.get("task_type"), a.get("rationale"))
    o, m = orch.add(a["project"], oid=a["orch"], harness=provider, cwd=cwd,
                    name=a.get("name") or None, by=addr.HUMAN)
    bus.send(m.address, f"Brief: {o.title}", a["brief"], orch=o.id, **{"from": addr.HUMAN})
    live = launch.launch_member(o, m, cwd, provider, model=a.get("model"),
                                task_type=a.get("task_type"), rationale=a.get("rationale"))
    return {"member": m.address, "session": live.session}


def _closeout(a):
    from . import address as addr, verbs
    return {"notes": verbs.closeout(a["orch"], addr.HUMAN)}


def _wake(a):
    from . import verbs
    return {"notes": verbs.wake(a["orch"])}


_ORCH = Arg("orch", kind="orch")
_SESSION = Arg("session", kind="session")
_SESSIONS = Arg("sessions", kind="session", own={"type": "array"})


def _own(name, kind_, type_, description="", optional=None):
    """An argument the CLI has no twin of; one that names a thing is described by its kind."""
    return Arg(name, kind=kind_, own={"type": type_, "description": description}, optional=optional)


ACTIONS: list[Action] = [
    Action("ask.answer", "Answer a question", _answer, ("answer",), [Arg("ask", kind="ask"), Arg("text")]),
    Action("ask.dismiss", "Dismiss a question: close it without an answer; the agent goes on with its own judgment",
           _dismiss, ("dismiss",), [Arg("ask", kind="ask")], spoken=False),
    Action("lid.set", "Lid mode on (asks for your fingerprint) or off", _lid, ("lid",),
           [_own("on", None, "boolean", "On (true) or off (false)")]),
    Action("awake.sleep", "Let the Mac sleep (drop every hold and timed wake)", _sleep),
    Action("orch.start", "Start an orchestration", _start, ("orch", "start"), [
        Arg("title"), Arg("description"), Arg("lead", kind="project", optional=False),
        Arg("members", cli="member", kind="project"), Arg("maxWait", cli="max_wait"),
        Arg("permissionMode", cli="permission_mode"), Arg("harness"), Arg("model")], spoken=False),
    Action("member.launch", "Launch a worker", _launch_worker, ("orch", "add"), [
        Arg("orch", kind="orch", optional=False), Arg("project", kind="project"), Arg("name"),
        Arg("brief", optional=False), Arg("harness"), Arg("model"), Arg("task_type"), Arg("rationale")], spoken=False),
    Action("orch.wake", "Wake an orchestration's stopped and paused agents", _wake, ("wake",),
           [Arg("orch", cli="target", kind="orch")]),
    Action("orch.closeout", "Close out a finished orchestration", _closeout, None, [_own("orch", "orch", "string")],
           spoken=False),
    Action("orch.done", "Mark an orchestration done (moves it to Finished; stops nothing)", _orch_done, ("orch", "end"),
           [Arg("orch", kind="orch", optional=False), Arg("summary", optional=True)],
           voice=Voice("done", "Mark an orchestration done (it moves to Finished; nothing is stopped). Reopening one "
                               "is just going to it.")),
    Action("orch.reopen", "Reopen a finished orchestration", _orch_reopen, None, [_own("orch", "orch", "string")]),
    # No CLI twin: as an MCP tool it would let any agent reach the lead of every other orchestration.
    Action("leads.message", "Message every lead: the lead of each active orchestration that has not stood down",
           _message_leads, None, [_own("message", None, "string", "The message, in your words"),
                                  _own("title", None, "string", "Its title", optional=True)],
           voice=Voice("message_all", "Send the person's message to every orchestrator: the lead of each active "
                                      "orchestration, in their words as said")),
    Action("orch.go", "Start a received orchestration (its agents do the work they planned)", _go, ("orch", "go"),
           [Arg("orch", kind="orch")]),
    Action("member.done", "Mark an agent in an orchestration done (it is told to clean up its worktree)", _member_done, None, [
        _own("orch", "orch", "string"), _own("member", "member", "string")]),
    Action("member.stop", "Stop an agent in an orchestration and keep it stopped (nothing wakes it until it is resumed)",
           _member_stop, ("orch", "stop"), [Arg("orch", kind="orch"), Arg("member", cli="address", kind="member")],
           voice=Voice("stop_agent", "Stop an agent in an orchestration and keep it stopped: nothing wakes it again "
                                     "until it is resumed"), ask_first=True),
    Action("member.remove", "Remove an agent from an orchestration (its session is stopped and it leaves the "
           "member list; the timeline keeps its work)", _member_remove, ("orch", "remove"),
           [Arg("orch", kind="orch"), Arg("member", cli="address", kind="member")],
           voice=Voice("remove_agent", "Remove an agent from an orchestration: it is stopped and taken off the "
                                       "orchestration's list of agents"), ask_first=True),
    Action("member.continue", "Continue an agent in a new session on the same or another provider",
           _member_continue, ("orch", "transfer"), [Arg("orch", kind="orch", optional=False),
           Arg("member", cli="address", kind="member"), Arg("harness"), Arg("session"), Arg("model")], spoken=False),
    Action("member.seat", "Put a session into an orchestration, or in place of one of its agents (that agent's session "
           "is stopped)", _seat, ("orch", "seat"), [Arg("orch", kind="orch", optional=False), _SESSION,
                                                   Arg("replace", kind="member")], spoken=False),
    Action("session.resume", "Resume a stopped session", _resume, ("resume",), [_SESSION, Arg("harness"), Arg("cwd"), Arg("prompt")]),
    Action("session.bring", "Bring a session open in another app here", _bring, ("bring",), [_SESSION]),
    Action("session.bring.cancel", "Stop waiting to bring a session here", _bring_cancel, ("bring",), [_SESSION]),
    Action("session.stop", "Stop one or more sessions (a loose one moves to Closed, where Resume brings it back)",
           _session_stop, None, [_SESSIONS],
           voice=Voice("stop", "Stop one or more sessions outside an orchestration (they move to Closed and can be "
                               "resumed)"), ask_first=True),
    Action("session.done", "Done with one or more loose sessions: stop them and move them to Closed", _session_stop,
           None, [_SESSIONS], ask_first=True),
    Action("session.reopen", "Resume a closed session", _session_reopen, None, [_own("session", "closed", "string")]),
    Action("session.track", "Track a loose session as a one-agent orchestration", _track, None,
           [_own("session", "session", "string")]),
    Action("session.show", "Show a session in the app it is open in", _show, None, [_own("session", "session", "string")]),
]
BY_NAME = {a.name: a for a in ACTIONS}

ALWAYS_ASK = {a.name for a in ACTIONS if a.ask_first}
