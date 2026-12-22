"""Launching an orchestration's agents, shared by the CLI and the cockpit."""
from __future__ import annotations

import os
import time

from . import address as addr
from . import bus, core, harness, projects
from . import orch as orch_mod
from .core import HQError


# A received orchestration is queued for the person: its agents plan and ask, and build nothing until Start.
PLAN_ONLY = ("It is RECEIVED, not started: {name} has not started the work. Until {name} presses Start, plan "
             "and do not build: no edits, commits, branches, deploys, or replies in the source. Read the item "
             "with `hq intake show {key}` and study your repo. Questions for {name}: `hq ask \"<question>\"`, "
             "one each, with --choice where it helps; no questions is fine. When your plan is posted: "
             "`hq status \"planned\"`, then `hq pause \"planned; waiting for {name} to start\" --on {handle}` and "
             "end your turn. Start wakes you.")


def member_kickoff(o: orch_mod.Orch, m: orch_mod.Member) -> str:
    text = (f"You are {m.address}, the {m.role} for {m.project} in the orchestration "
            f"\"{o.title}\" ({o.id}), led by {o.lead}. Your brief is on the hq bus: run "
            f"`hq msg read`. Report with `hq status`, `hq progress`, `hq ask` and `hq done`; wait for "
            f"replies with `hq wait` in the background. Act only on this orchestration. Follow the "
            f"join-orchestration skill: review the plan against your repo and push back where it does not fit.")
    if o.queued:
        text += (" " + PLAN_ONLY.format(key=o.intake, name=addr.NAME, handle=addr.HUMAN)
                 + " Send your plan to the lead with `hq msg send`.")
    return text


def lead_kickoff(o: orch_mod.Orch, members: list[dict], by: str = addr.HUMAN, brief: bool = False) -> str:
    listed = "; ".join(f"{p['repo']} ({p['path'] or 'folder not found'})" for p in members) \
        or "none chosen: decide whether you need any"
    who = (f"{addr.NAME} from the CLI Cockpit" if by == addr.HUMAN else
           f"{by} for {addr.NAME}; it is not a member, so report through `hq status` and `hq ask`, not to it")
    return (f"You lead the orchestration \"{o.title}\" ({o.id}) as {o.lead}, started by {who}. "
            f"Goal: {o.description} " + ("Your brief is on the hq bus: run `hq msg read` first. " if brief else "") +
            f"Members named: {listed}. Plan the work, then brief "
            f"and launch each member with `hq orch add <project> --cwd <path> --role <role> --brief-file "
            f"<file> --launch` (each gets its own worktree). Lead it with the orchestrate skill (roles, pushback, "
            f"peer review, sign-offs, decisions ledger, all on hq): `hq orch show`, `hq progress`, `hq status`, "
            f"`hq ask --blocking` for {addr.NAME}, `hq wait` in the background, `hq done` once every member has "
            f"stood down.")


def received_lead_kickoff(o: orch_mod.Orch, members: list[str]) -> str:
    listed = ", ".join(members) or "none named: decide whether you need any"
    return (f"You lead the orchestration \"{o.title}\" ({o.id}) as {o.lead}. It came in as {o.intake} and was "
            f"set up by a receiver. Goal: {o.description} Projects the receiver named: {listed}. "
            + PLAN_ONLY.format(key=o.intake, name=addr.NAME, handle=addr.HUMAN) +
            f" Add the members you need with `hq orch add <project> --cwd <path> --role <role> --brief-file "
            f"<file> --launch` ({projects.where_text()}; --cwd is optional for a repo it finds); "
            f"they plan their parts too. Post the whole plan to the orchestration with "
            f"`hq msg send @{o.id} \"Plan\" --file <file>` before you pause.")


def launch_member(o: orch_mod.Orch, m: orch_mod.Member, cwd: str, harness_name: str | None = None,
                  permission_mode: str | None = None, worktree: bool = True,
                  prompt: str | None = None) -> harness.Session:
    """Start a member's session with its address, in its own worktree when cwd is a git repo."""
    cwd = os.path.realpath(cwd)
    if not os.path.isdir(cwd):
        raise HQError(f"no folder {cwd}.")
    env = {"HQ_ADDRESS": m.address}
    if os.environ.get("HQ_HOME"):
        env["HQ_HOME"] = str(core.home())          # members share the lead's hq home
    task = addr.split(m.address)[1]
    name = f"{o.title} · {m.project}" + (f" · {task.removeprefix(o.id + '.')}" if task != o.id else "")
    # Agents never work in a repo's main checkout: each launched member gets its own worktree.
    tree = addr.slug(f"hq-{task}", 60) if worktree and addr.in_git(cwd) else None
    harness_name = harness_name or harness.default()
    adapter = harness.adapter(harness_name)
    live = adapter.launch(cwd, name, env, prompt or member_kickoff(o, m), worktree=tree,
                          permission_mode=permission_mode)
    if tree:
        live = _in_worktree(adapter, live, tree)
    orch_mod.set_session(o, m.address, live.session, harness_name, live.cwd or cwd)
    return live


def _in_worktree(adapter, live: harness.Session, tree: str, wait: float = 15.0) -> harness.Session:
    """A new session reports the folder it was started in for a moment before it moves into the
    worktree made for it. Resume needs the worktree, so wait until the session reports it."""
    deadline = time.monotonic() + wait
    while not live.cwd.rstrip("/").endswith("/" + tree) and time.monotonic() < deadline:
        time.sleep(0.5)
        live = next((s for s in adapter.sessions() if s.session == live.session), live)
    if not live.cwd.rstrip("/").endswith("/" + tree):
        raise HQError(f"session {live.session} started but never reported its worktree {tree}; "
                      f"it is running in {live.cwd}.")
    return live


def start_with_lead(title: str, description: str, lead: dict, members: list[dict], by: str,
                    max_wait: float = orch_mod.DEFAULT_MAX_WAIT, harness_name: str | None = None,
                    permission_mode: str | None = None, brief: str | None = None
                    ) -> tuple[orch_mod.Orch, harness.Session]:
    """An orchestration whose lead is a new session in the lead project, started by the person from the
    cockpit or by any agent (`hq orch start --lead`), which need not be in it.

    lead and members are projects ({"repo", "path"}); the lead launches the members itself. A brief is the
    lead's first message.
    """
    if not lead.get("path"):
        raise HQError(f"no folder found for {lead.get('repo')} (no agent has worked in it); give its folder.")
    o = orch_mod.create(title, description, lead["repo"], by, max_wait)
    m = o.members[o.lead]
    if brief and brief.strip():
        bus.send(o.lead, f"Brief: {o.title}", brief)
    others = [p for p in members if p["repo"] != lead["repo"]]
    live = launch_member(o, m, lead["path"], harness_name, permission_mode,
                         prompt=lead_kickoff(o, others, by, bool(brief and brief.strip())))
    return orch_mod.get(o.id), live
