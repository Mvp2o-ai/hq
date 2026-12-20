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
| "add existing orchestrations to the cockpit" | work out which sessions belong together (`hq sessions`, the old bus, plans), then `hq orch adopt --title … --description … --member project=SESSION_ID[:lead] …` per group (a second agent from one project: `project=SESSION_ID:member:<short name>`) |

## As a member of an orchestration

- Read your brief: `hq msg read`. Reply with `hq msg reply <seq> "<title>" "<body>"`.
- Report: `hq status "<one line>"` and `hq progress <0-100> "<note>"`.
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
