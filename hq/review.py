"""Reviews after done: the infrastructure reviews what a member shipped, so no agent has to remember to.

When a member that changed code calls `done`, hq fires off a reviewer and lets the done stand: the orchestration
ends as it always did, CI/CD is untouched. The reviewer is a fresh session from the same project, leading its own
small orchestration ("Review: ..."), reading the commits that shipped (the member's base..head). It ends one of two
ways, through its own tools: `review pass`, or `review fix`, which starts a follow-up fix orchestration that lines
the fix up and waits for the person's go before it ships the normal way. Every fix needs a person's yes, so reviews
of fixes can never run away on their own.
"""
from __future__ import annotations

import os
import subprocess
import sys

from . import address as addr
from . import core, harness
from . import orch as orch_mod
from .core import HQError

TIMELINE_COMMITS = 30                  # commits listed in the reviewer's brief; the range has them all


def git(cwd: str, *args: str) -> str | None:
    try:
        out = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def head(cwd: str | None) -> str | None:
    """The commit a folder is on, when it is a git checkout: a member's base, recorded when it joins."""
    return git(cwd, "rev-parse", "HEAD") if cwd and os.path.isdir(cwd) else None


def repo_of(cwd: str) -> str:
    """The main checkout a worktree belongs to (hq's worktrees live in <repo>/.claude/worktrees/)."""
    return cwd.split("/.claude/worktrees/")[0]


def shipped(o: orch_mod.Orch, m: orch_mod.Member) -> dict | None:
    """What a member shipped: {"repo", "base", "head", "commits", "uncommitted"}, or None when it changed no code.
    The base is the commit it joined on; a member from before hq recorded one counts its commits since the
    orchestration started."""
    cwd = m.cwd or ""
    now = head(cwd)
    if not now:
        return None
    base = m.base
    if not base:
        first = (git(cwd, "rev-list", "--reverse", f"--since={core.iso(o.started)}", "HEAD") or "").split()
        base = git(cwd, "rev-parse", f"{first[0]}^") if first else None
    if not base or base == now:
        return None
    log = git(cwd, "log", "--format=%h %s", f"{base}..{now}")
    if not log:
        return None
    dirty = git(cwd, "status", "--porcelain")
    return {"repo": repo_of(cwd), "base": base, "head": now, "commits": log.splitlines(), "uncommitted": bool(dirty)}


def review_of(oid: str, events: list[dict] | None = None) -> dict | None:
    """A review orchestration's subject ({"of", "member", "repo", "base", "head", "summary"}), else None."""
    for e in events if events is not None else core.events():
        if e.get("kind") == "orch.start" and e.get("orch") == oid:
            return e.get("review")
    return None


# ----- Firing a review at done -------------------------------------------------------------------------------

def fire(oid: str, address: str) -> None:
    """Fire off the review of a member that just stood down, when it shipped code, without waiting on it: a done
    never fails or slows because a reviewer could not start. A review orchestration's own members are never
    reviewed."""
    if review_of(oid):
        return
    o = orch_mod.get(oid)
    m = o.members.get(address)
    if m is None or shipped(o, m) is None:
        return
    _spawn([sys.executable, "-m", "hq", "review-launch", oid, address])


def _spawn(argv: list[str]) -> None:
    log = core.home() / "logs" / "review.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    # The reviewer is launched by hq, not as the author: drop the author's address and every harness's session id.
    drop = {"HQ_ADDRESS", "HQ_SESSION_ID", *harness.session_envs().values()}
    env = {k: v for k, v in os.environ.items() if k not in drop}
    with open(log, "a") as out:
        subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True, env=env)


def launch_review(oid: str, address: str) -> str | None:
    """Start the reviewer for what `address` shipped in `oid`. Returns the review orchestration's id, or None when
    the member changed no code."""
    from . import launch
    o = orch_mod.get(oid)
    m = o.members.get(address)
    if m is None:
        raise HQError(f"{address} is not in {oid}.")
    work = shipped(o, m)
    if work is None:
        return None
    subject = {"of": oid, "member": address, "repo": work["repo"], "base": work["base"], "head": work["head"],
               "summary": (m.done or {}).get("summary", "")}
    title = f"Review: {o.title} · {m.project}"
    description = (f"Review what {address} shipped in {m.project} for {oid} "
                   f"({work['base'][:8]}..{work['head'][:8]}, {len(work['commits'])} commits).")
    r, _ = launch.start_with_lead(title, description, {"repo": m.project, "path": work["repo"]}, [], addr.HQ,
                                  kickoff=lambda r: review_kickoff(r, o, m, work), review=subject)
    core.append({"kind": "review", "orch": oid, "from": addr.HQ, "member": address, "verdict": "started",
                 "review": r.id, "head": work["head"]})
    return r.id


def review_kickoff(r: orch_mod.Orch, o: orch_mod.Orch, m: orch_mod.Member, work: dict) -> str:
    from .launch import TOOLS
    listed = "; ".join(work["commits"][:TIMELINE_COMMITS]) + (
        f"; and {len(work['commits']) - TIMELINE_COMMITS} more" if len(work["commits"]) > TIMELINE_COMMITS else "")
    left = (" It also left uncommitted changes in its worktree; they did not ship, so they are not yours to review."
            if work["uncommitted"] else "")
    summary = (m.done or {}).get("summary", "")
    return (f"You review shipped code, as {r.lead} in \"{r.title}\" ({r.id}). {m.address} stood down from "
            f"\"{o.title}\" ({o.id}) after shipping these commits in {work['repo']} "
            f"({work['base']}..{work['head']}): {listed}.{left} Its summary: \"{summary}\". You are a fresh reviewer "
            f"from {m.project}: you change no code and ship nothing. Read the repo's AGENTS.md and CLAUDE.md, then "
            f"review the actual changes (`git -C {work['repo']} diff {work['base']} {work['head']}`), not the summary. "
            f"Look for what breaks: wrong behaviour, security holes, data loss or corruption, a broken contract with "
            f"another repo or client, a deploy or migration that can fail. Check every claim against the code. Then end "
            f"with exactly one of: `review_pass` (note: one line on what you checked; nits and style go here and never "
            f"become a fix), or `review_fix` (findings: each one with its severity, file:line, what goes wrong, and the "
            f"fix you recommend) when something breaks or risks security or data. hq then starts a fix orchestration "
            f"that lines the fix up and waits for {addr.NAME}'s go. Either one ends this review. The author has stood "
            f"down: do not message it. {TOOLS}")


# ----- The reviewer's verdicts -------------------------------------------------------------------------------

def _mine() -> tuple[addr.Identity, orch_mod.Orch, dict]:
    me = addr.whoami()
    r = orch_mod.require(me)
    subject = review_of(r.id)
    if subject is None or me.address != r.lead:
        raise HQError("only a reviewer hq started gives a verdict: `review pass` and `review fix` end a review.")
    return me, r, subject


def approve(note: str) -> orch_mod.Orch:
    """The reviewer found nothing to fix. The pass goes on the reviewed orchestration's timeline; the review ends."""
    from . import verbs
    if not note.strip():
        raise HQError("say what you checked, in one line.")
    me, r, subject = _mine()
    core.append({"kind": "review", "orch": subject["of"], "from": me.address, "member": subject["member"],
                 "verdict": "pass", "review": r.id, "head": subject["head"], "note": note.strip()})
    o, _ = verbs.done(f"Approved {subject['head'][:8]}: {note.strip()}")
    return o


def request_fix(findings: str) -> orch_mod.Orch:
    """The reviewer found something to fix: hq starts a fix orchestration in the same project, which lines the
    fix up and waits for the person's go. The review ends. Returns the fix orchestration."""
    from . import launch, verbs
    if not findings.strip():
        raise HQError("give the findings: severity, file:line, what goes wrong, the fix you recommend.")
    me, r, subject = _mine()
    o = orch_mod.get(subject["of"])
    project = addr.split(subject["member"])[0]
    title = f"Fix: {o.title} · {project}"
    description = (f"Follow-up fix from the review of {o.id} ({r.id}): line it up, then wait for {addr.NAME}'s go "
                   f"before it ships.")
    brief = (f"Findings from {me.address}, reviewing what {subject['member']} shipped in {project} for {o.id} "
             f"({subject['base']}..{subject['head']}):\n\n{findings.strip()}")
    fix, _ = launch.start_with_lead(title, description, {"repo": project, "path": subject["repo"]}, [], me.address,
                                    brief=brief, kickoff=lambda f: fix_kickoff(f, o), fix_of=r.id)
    core.append({"kind": "review", "orch": o.id, "from": me.address, "member": subject["member"],
                 "verdict": "fix", "review": r.id, "fix": fix.id, "head": subject["head"]})
    verbs.done(f"Fix needed: {fix.id} lines it up and waits for {addr.NAME}'s go")
    return fix


def fix_kickoff(f: orch_mod.Orch, o: orch_mod.Orch) -> str:
    from .launch import TOOLS
    return (f"You lead \"{f.title}\" ({f.id}) as {f.lead}: a follow-up fix from the review of \"{o.title}\" "
            f"({o.id}). The review's findings are your brief: read it with `msg_read` first. Line the fix up, then "
            f"wait for {addr.NAME}'s go. 1) You are in your own worktree; work only there. Check each finding against "
            f"the code, and drop any that does not hold, saying why. 2) Line up the change: edit in your worktree and "
            f"test it there. No commits to shared branches, pushes, deploys or releases yet. 3) File one blocking `ask` "
            f"for {addr.NAME}: the fix in a few plain lines, then \"Go?\", with choices \"Go\" and \"Not needed\". Then "
            f"`pause` (on {addr.HUMAN}) and end your turn; the answer wakes you. On Go: ship it the normal way for "
            f"this repo (develop, then main, verify the deploy, clean up), then `done`. On Not needed: `done` with "
            f"that as the summary. {TOOLS}")
