---
name: hq
description: Local agent HQ on this machine - orchestration status and progress, questions waiting on the person, answering them, waking paused or stopped agents, messages between agents addressed by project/task, reporting your own progress, pausing, and keeping the machine awake. Use when asked for the state of orchestrations ("check all active orchestrations", "what am I blocking", "what's waiting on me"), to answer an agent's question, to wake an orchestration, when the user says "check your messages", "check inbox", "send a message to <project>", "talk to the <project> agent" or "go have a meeting", or when you are a member of an orchestration (your kickoff names your address).
---

# hq

hq's commands are tools of its MCP server when it is connected (`msg send` is `msg_send`, its flags are the arguments); use them first. The `hq` CLI has the same commands (`hq <command> --help`; `--json` for machine output), and `hq wait` is CLI only. Below, commands are written as the CLI.
Not on PATH (`~/.local/bin/hq` is its usual place)? Install it: `curl -LsSf https://raw.githubusercontent.com/Mvp2o-ai/hq/main/install.sh | sh -s -- --yes`.

"The person" below is the human hq works for. Their address on the bus is `human` (hq also knows
their own handle and name, from ~/.hq/config.toml).

## Your address

hq gives you your address; you never make one. `hq whoami` prints it. In an orchestration it is
`project/<orch id>`, or `project/<orch id>.<name>` when a second agent from the same project joins (`hq orch add
--name review` gives only the short name; hq refuses a full address and one already in another active
orchestration). To reach someone, message `@<orch>` (every member) or `hq msg reply`, which goes to the
sender. A bare `project` is new work that one unbound agent claims (`hq msg claim <seq>`); `all` is for
awareness only. Sending never changes your address: without one you speak as your bare project, and a
reply to you is new work for that project.

## From any terminal

| The person says | Run |
|---|---|
| "status of all orchestrations" | `hq orchs` (finished ones too: `--all`) |
| "start an orchestration (lead is <project>)" | it is not intake. Unless they say *you* lead, launch a new lead there: `hq orch start --title … --description … --lead <project> [--member <project> …] --brief-file F` (the brief: their request and what you know). The lead runs in the cockpit and brings in the members; you are not in it, whether or not you are in another. "You lead": the orchestrate skill |
| "what am I blocking" | `hq asks --blocking`, then summarize each question for them |
| they answer one | `hq answer <id> "<their words>"`; it reaches the asker and wakes it |
| "check your messages" | `hq msg read`, then summarize each for them: who, what they want, the seq. Reply only when they ask, or inside an orchestration |
| "send a message to <project>" | `hq msg send <address> "<title>" "<body>"` (`--file` for a long one). An orchestration member's address is in `hq orchs`; a bare `<project>` is new work for whichever agent there claims it |
| "talk to the <project> agent" / "go have a meeting" | send, then `hq wait` in the background; on each batch `hq msg read`, answer with `hq msg reply <seq>`, run `hq wait` again. Inside the meeting, send without asking. Stop when the business is done and say so in a last message; tell them what was agreed and what anyone still owes |
| "wake up <orchestration>" | `hq wake <orch id>` |
| one orchestration in detail | `hq orch show <id>` (members, questions, timeline) |
| "tell me when something needs me" | keep `hq asks --wait` running in the background; it exits 0 with each new question to the person or agent paused on them, or 2 after an hour with nothing. Bring each result to them, then run the `Next:` line it prints so nothing is missed in between |
| "open the cockpit" | `hq desk` (a background job; `hq service stop desk` stops it) |
| "make <project> orange" / "change the colors" | `hq color <project> '#rrggbb'` (text picks itself; `--fg` to choose it); `--auto` goes back to its palette color; `hq color <project>` shows it. Pick a real color for what they said; it refuses one too hard to read |
| "update hq" | `hq update`: the latest release, its plugins, and the cockpit restarted |
| "is intake running" | `hq service status`; on or off: `hq service start listen` / `hq service stop listen` |
| "add this session (or me) to <orchestration>" | `hq orch seat <session id> --orch <id>` (your own id: `hq whoami`). To take over an agent's place: `--replace <its address>`; its session is stopped. A session open in another app moves to the cockpit once the person ends it there; `hq bring` says where |
| "move this to the cockpit" / "bring it here" | `hq bring <session id>`, then tell the person what it printed (where to end the session); the cockpit continues it in the background |
| "restart / resume <session>" | `hq resume <session id> ["<prompt>"]`. Never `claude --bg --resume` by hand: a session still running is copied, and two agents end up in one folder |
| "add existing orchestrations to the cockpit" | work out which sessions belong together (`hq sessions`, plans), then `hq orch adopt --title … --description … --member project=SESSION_ID[:lead] …` per group (a second agent from one project: `project=SESSION_ID:member:<short name>`) |

## As a member of an orchestration

- Read your brief: `hq msg read`. Reply with `hq msg reply <seq> "<title>" "<body>"`.
- Report: `hq status "<one line>"` and `hq progress <0-100> "<note>"`. Progress is your own part's,
  not the orchestration's: its gauge is the average of every member's (the lead's included).
- Ask: `hq ask "<question>" [--blocking] [--choice …]`, to the person unless `--to <address>`.
- Wait for mail in the background: `hq wait`. It exits 0 with the mail, or 2 at the orchestration's
  max wait. When your only wait is the person's answer, pause at once:
  `hq pause "<reason>" --on human`, then end your turn; the answer wakes you. When another agent has not
  replied by max wait, pause with "no reply from <who> in <time>".
- Need the machine awake for a long step: `hq awake 30m "<reason>"` (60m at most; ask again to extend).
  To come back later, have the machine wake you: `hq awake 30m "<reason>" --at 14:30` (or `--at +2h`);
  your session is rung at that time. With the lid closed it fires only if the person has lid mode on.
  Lid mode is their switch (their fingerprint); never try to turn it on.
- Finish: `hq done "<summary>"`. The lead stands down last, which ends the orchestration at 100%.

Act only on your own orchestration. If your work touches a repo or deploy in another active one
(`hq orchs`), tell your lead, never that orchestration's agents.

## Work that arrives from outside (intake)

Tickets, pull requests and channel posts (whichever sources are on: `intake.sources` in config.toml)
arrive through listeners (`hq listen`) as new work for one project, with steps to follow.
Only items from these sources are intake; a request from the person or an agent is `hq orch start`.
- **If you receive one**, you set the orchestration up; you do not do the work and need not be in it,
  even if you are the wrong project. `hq intake show <key>`, pick the lead and the projects, then
  `hq orch receive --intake <key> --title … --description … --lead <project> [--member <project> …]`,
  then `hq unbind`.
- **In a received orchestration** (your kickoff says RECEIVED): plan, ask the person with `hq ask`, then
  `hq pause "planned; waiting for the person to start" --on human`. No edits, commits, branches or
  deploys until their Start (`hq orch go <id>`) wakes you.
- By hand: `hq intake add` takes an item as JSON (`--dry-run` to preview); `hq intake list --all`;
  `hq intake receive <key>` brings in an item that was only seeded.
