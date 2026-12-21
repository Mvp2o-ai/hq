---
name: hq
description: Local agent HQ on this Mac - orchestration status and progress, questions waiting on Sam, answering them, waking paused or stopped agents, messages between agents addressed by project/task, reporting your own progress, pausing, and keeping the Mac awake. Use when asked for the state of orchestrations ("check all active orchestrations", "what am I blocking", "what's waiting on me"), to answer an agent's question, to wake an orchestration, to message another agent, or when you are a member of an orchestration (your kickoff names your address).
---

# hq

`hq` is a CLI on PATH. `hq <command> --help` documents each command; `--json` gives machine output.

## Your address

hq gives you your address; you never make one. `hq whoami` prints it. In an orchestration it is
`project/<orch id>`, or `project/<orch id>.<name>` when a second agent from the same project joins (`hq orch add
--name review` gives only the short name; hq refuses a full address and one already in another active
orchestration). To reach someone, message `@<orch>` (every member) or `hq msg reply`, which goes to the
sender. A bare `project` is new work that one unbound agent claims (`hq msg claim <seq>`); `all` is for
awareness only.

## From any terminal

| Sam says | Run |
|---|---|
| "status of all orchestrations" | `hq orchs` (finished ones too: `--all`) |
| "what am I blocking" | `hq asks --blocking`, then summarize each question for Sam |
| Sam answers one | `hq answer <id> "<his words>"`; it reaches the asker and wakes it |
| "wake up <orchestration>" | `hq wake <orch id>` |
| one orchestration in detail | `hq orch show <id>` (members, questions, timeline) |
| "tell me when something needs me" | keep `hq asks --wait` running in the background; it exits 0 with each new question to Sam or agent paused on him, or 2 after an hour with nothing. Bring each result to Sam, then run the `Next:` line it prints so nothing is missed in between |
| "open the cockpit" | `hq desk` (a background job; `hq service stop desk` stops it) |
| "is intake running" | `hq service status`; on or off: `hq service start listen` / `hq service stop listen` |
| "add existing orchestrations to the cockpit" | work out which sessions belong together (`hq sessions`, the old bus, plans), then `hq orch adopt --title … --description … --member project=SESSION_ID[:lead] …` per group (a second agent from one project: `project=SESSION_ID:member:<short name>`) |

## As a member of an orchestration

- Read your brief: `hq msg read`. Reply with `hq msg reply <seq> "<title>" "<body>"`.
- Report: `hq status "<one line>"` and `hq progress <0-100> "<note>"`. Progress is your own part's,
  not the orchestration's: its gauge is the average of every member's (the lead's included).
- Ask: `hq ask "<question>" [--blocking] [--choice …]`, to Sam unless `--to <address>`.
- Wait for mail in the background: `hq wait`. It exits 0 with the mail, or 2 at the orchestration's
  max wait. When your only wait is Sam's answer, pause at once:
  `hq pause "<reason>" --on sam`, then end your turn; the answer wakes you. When another agent has not
  replied by max wait, pause with "no reply from <who> in <time>".
- Need the Mac awake for a long step: `hq awake 30m "<reason>"` (60m at most; ask again to extend).
  To come back later, have the Mac wake you: `hq awake 30m "<reason>" --at 14:30` (or `--at +2h`);
  your session is rung at that time. With the lid closed it fires only if Sam has lid mode on. Lid
  mode is Sam's switch (his fingerprint); never try to turn it on.
- Finish: `hq done "<summary>"`. The lead stands down last, which ends the orchestration at 100%.

Act only on your own orchestration. If your work touches a repo or deploy in another active one
(`hq orchs`), tell your lead, never that orchestration's agents.

## Work that arrives from outside (intake)

Linear tickets labelled `agent-candidate`, open PRs in Mvp2o-ai, and posts in Slack `#agents-ready`
arrive through listeners (`hq listen`) as new work for one project, with steps to follow.
- **If you receive one**, you set the orchestration up; you do not do the work and need not be in it,
  even if you are the wrong project. `hq intake show <key>`, pick the lead and the projects, then
  `hq orch receive --intake <key> --title … --description … --lead <project> [--member <project> …]`,
  then `hq unbind`.
- **In a received orchestration** (your kickoff says RECEIVED): plan, ask Sam with `hq ask`, then
  `hq pause "planned; waiting for Sam to start" --on sam`. No edits, commits, branches or deploys
  until Sam's Start (`hq orch go <id>`) wakes you.
- By hand: `hq intake add` takes an item as JSON (`--dry-run` to preview); `hq intake list --all`;
  `hq intake receive <key>` brings in an item that was only seeded.
