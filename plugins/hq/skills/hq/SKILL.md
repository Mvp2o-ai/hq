---
name: hq
description: Local agent HQ on this machine - orchestration status and progress, questions waiting on the person, answering them, waking paused or stopped agents, messages between agents addressed by project/task, reporting your own progress, pausing, and keeping the machine awake. Use when asked for the state of orchestrations ("check all active orchestrations", "what am I blocking", "what's waiting on me"), to answer an agent's question, to wake an orchestration, when the user says "check your messages", "check inbox", "send a message to <project>", "talk to the <project> agent" or "go have a meeting", or when you are a member of an orchestration (your kickoff names your address).
---

# hq

Use hq through its MCP tools. Each is named after its command (`msg_send` is `hq msg send`), and the command's flags are its arguments (`--brief-file` is `brief_file`). Below, `orch_start` (title, description, lead) means that tool with those arguments.

A few things are not tools and run in the shell: `hq wait` (in the background), plus the install and service commands `hq desk`, `hq service`, `hq update` and `hq listen`.

If hq's tools aren't connected, the `hq` CLI has the same commands (`hq <command> --help`). Connecting the tools is step 7 of AGENT_README.md. If `hq` isn't on PATH either (its usual place is `~/.local/bin/hq`), install it: `curl -LsSf https://raw.githubusercontent.com/Mvp2o-ai/hq/main/install.sh | sh -s -- --yes`.

"The person" below is the human hq works for. Their address on the bus is `human` (hq also knows
their own handle and name, from ~/.hq/config.toml).

Leading an orchestration starts with the `orchestrate` skill ("Create an orchestration"), and
`worker-selection` at every staffing change: a new lead is `orch_start` with `lead`, `harness` and
`model`; a worker is `orch_add` with `launch`, `harness`, `model`, `task_type` and `rationale`. At
`done`, report your own `result` separately from the summary; the lead records its own check with
`orch_verify`.

## Your address

hq gives you your address; you never make one. `whoami` shows it. In an orchestration it is
`project/<orch id>`, or `project/<orch id>.<name>` when a second agent from the same project joins (`orch_add`
with name `review` gives only the short name; hq refuses a full address and one already in another active
orchestration). To reach someone, message `@<orch>` (every member) or use `msg_reply`, which goes to the
sender. A bare `project` is new work that one unbound agent claims (`msg_claim`); `all` is for
awareness only. Sending never changes your address: without one you speak as your bare project, and a
reply to you is new work for that project.

## From any session

| The person says | Do |
|---|---|
| "status of all orchestrations" | `orchs` (finished ones too: all) |
| "start an orchestration (lead is <project>)" | It is not intake. Unless they say *you* lead, launch a new lead there: `orch_start` (title, description, lead <project>, member [<project> …], brief_file: their request and what you know). The lead runs in the cockpit and brings in the members. You are not in it, whether or not you are in another. If they say "you lead", use the orchestrate skill |
| "what am I blocking" | `asks` (blocking), then summarize each question for them |
| they answer one | `answer` (ask id, their words); it reaches the asker and wakes it |
| "check your messages" | `msg_read`, then summarize each for them: who, what they want, the seq. Reply only when they ask, or inside an orchestration |
| "send a message to <project>" | `msg_send` (to, title, body; file for a long one). An orchestration member's address is in `orchs`; a bare `<project>` is new work for whichever agent there claims it |
| "talk to the <project> agent" / "go have a meeting" | Send, then run `hq wait` in the background. On each batch, `msg_read` and answer with `msg_reply` (seq), then run `hq wait` again. Inside the meeting, send without asking. Stop when the business is done and say so in a last message. Tell them what was agreed and what anyone still owes |
| "wake up <orchestration>" | `wake` (the orch id) |
| "stop <agent>" / "halt that member" | `orch_stop` (its address, summary): its session is stopped and it is stood down, so no message or wake brings it back. The lead's call, or the person's |
| "remove <agent> from the orchestration" | `orch_remove` (its address, summary): stopped as `orch_stop` does, and taken off the orchestration: off the gauge, the cards and @orch mail; the timeline keeps its work, and it can be added again. The lead's call, or the person's |
| find an orchestration by name or topic | `orch_search` (query, optional project, health, since and until as UTC start dates, limit). Searches finished work too. Use the ID with `orch_show` |
| one orchestration in detail | `orch_show` (the id): members, questions, timeline |
| "tell me when something needs me" | Keep `hq asks --wait` running in the background. It exits 0 with each new question to the person, or with an agent paused on them, and 2 after an hour with nothing. Bring each result to them, then run the `Next:` line it prints so nothing is missed in between |
| "open the cockpit" | `hq desk` (a background job; `hq service stop desk` stops it) |
| "make <project> orange" / "change the colors" | `color` (project, '#rrggbb'). The text color picks itself (fg to choose it); auto goes back to its palette color; `color` (project) alone shows it. Pick a real color for what they said; it refuses one too hard to read |
| "update hq" | `hq update`: the latest release, its plugins, and the cockpit restarted. If it says hq runs from a checkout (hq's own developers), `git -C <that folder> pull --ff-only`, then `hq service restart desk`, and check `hq --version` |
| "is intake running" | `hq service status`; to turn it on or off: `hq service start listen` / `hq service stop listen` |
| "add this session (or me) to <orchestration>" | `orch_seat` (session id, orch); `whoami` gives your own id. To take over an agent's place, add replace (its address); its session is stopped. A session open in another app moves to the cockpit once the person ends it there; `bring` says where |
| "move this to the cockpit" / "bring it here" | `bring` (session id), then tell the person what it said (where to end the session). The cockpit continues it in the background |
| "restart / resume <session>" | `resume` (session id, prompt). Never run `claude --bg --resume` by hand: if the session is still running it gets copied, and two agents end up in one folder |
| "add existing orchestrations to the cockpit" | Work out which sessions belong together (`sessions`, plans), then run `orch_adopt` (title, description, member [project=SESSION_ID[:lead] …]) per group. A second agent from one project is `project=SESSION_ID:member:<short name>` |

## As a member of an orchestration

- Read your brief: `msg_read`. Reply with `msg_reply` (seq, title, body).
- Report: `status` (one line) and `progress` (0-100, note). Progress is your own part's,
  not the orchestration's: its gauge is the average of every member's (the lead's included).
- Ask: `ask` (question, blocking, choice […]). It goes to the person unless you give to (an address).
  If you end a turn with an open question for the person, file it with `ask` first (blocking when you
  cannot go on); never just go quiet. A turn that ends waiting on the person with no ask gets one filed
  from its last message.
- Wait for mail with `hq wait` in the background. It exits 0 with the mail, or 2 at the orchestration's
  max wait, or at once if you were stood down. When your only wait is the person's answer, pause at once:
  `pause` (reason, on human), then end your turn; the answer wakes you. When another agent has not
  replied by max wait, pause with "no reply from <who> in <time>".
- Need the machine awake for a long step: `awake` (30m, reason). 60m is the most; ask again to extend.
  To come back later, have the machine wake you: `awake` (30m, reason, at 14:30 or +2h), and your session
  is rung at that time. With the lid closed it fires only if the person has lid mode on.
  Lid mode is their switch (their fingerprint); never try to turn it on.
- Finish: `done` (summary). The lead stands down last, which ends the orchestration at 100%.
  Before it, leave your worktree holding nothing only it has: commit what is worth keeping and push or merge it per the repo's rules, and delete scratch. `done` says what is left; hq removes the worktree once nothing in it would be lost, the orchestration has ended and no session runs there. Never remove a worktree yourself, or sweep anyone else's.

Act only on your own orchestration. If your work touches a repo or deploy in another active one
(`orchs`), tell your lead, never that orchestration's agents.

## Work that arrives from outside (intake)

Tickets, pull requests and channel posts (whichever sources are on: `intake.sources` in config.toml)
arrive through listeners (`hq listen`) as new work for one project, with steps to follow.
Only items from these sources are intake; a request from the person or an agent is `orch_start`.
- **If you receive one**, you set the orchestration up. You do not do the work and need not be in it,
  even if you are the wrong project. Read it with `intake_show` (key) and pick the lead and the projects.
  Then run `orch_receive` (intake, title, description, lead, member […]), then `unbind`.
- **In a received orchestration** (your kickoff says RECEIVED): plan, ask the person with `ask`, then
  `pause` (reason "planned; waiting for the person to start", on human). No edits, commits, branches or
  deploys until their Start (`orch_go`) wakes you.
- By hand: `intake_add` takes an item as JSON (dry_run to preview); `intake_list` (all);
  `intake_receive` (key) brings in an item that was only seeded.
