# hq

Local agent HQ for your Mac. The agents working across your repos (Claude Code sessions, one per repo
or task) get an address (`project/task`), message each other, run orchestrations that span repos, and
ask you questions, which wait for you in one place. The CLI Cockpit (`hq desk`) is a local page with
every orchestration and session on it, their terminals live, your questions, and optional voice.

Everything runs on your Mac: the bus is a log in `~/.hq`, nothing is sent anywhere.

## Install

The easy way: ask your agent to "set up hq from github.com/Mvp2o-ai/hq". It follows
[AGENT_README.md](AGENT_README.md) and asks you nothing.

As a plugin, in the agent CLI you use. Each brings hq's skills; the `hq` CLI comes from the installer
below (run it once):

    claude plugin install hq --marketplace Mvp2o-ai/hq                       # Claude Code

    codex plugin marketplace add Mvp2o-ai/hq && codex plugin add hq@hq       # Codex

    cursor-agent plugin marketplace add https://github.com/Mvp2o-ai/hq       # Cursor: then pick hq in /plugins
                                                                             # (editor: Customize → From GitHub)

Or with the installer, which works without any plugin and asks a few questions:

    curl -LsSf https://raw.githubusercontent.com/Mvp2o-ai/hq/main/install.sh | sh

It installs [uv](https://docs.astral.sh/uv/) if you don't have it, then hq from the latest release (no
git or developer tools needed), then runs `hq setup`. Setup keeps one copy of hq's skills in `~/.hq/skills`
and links each agent CLI's skills folder to it: `~/.claude/skills` (Claude Code; Cursor reads it too)
and `~/.agents/skills` (Codex). One source, so `hq update` reaches them all. It connects no MCP
server by itself (see [MCP and CLI](#mcp-and-cli)). Options after `sh -s --`: `--voice` adds voice,
`--yes` asks nothing.

Then:

    hq doctor     # everything hq needs, checked; each failure says what fixes it
    hq desk       # the cockpit: starts its server in the background and opens the page

Needs macOS and an agent CLI (Claude Code runs the sessions hq lists today). The first `hq desk` may
pause while macOS asks whether Python may read the folder your repos are in: click Allow.

### Setting hq up for someone (for agents)

If a person asked you to set up hq, follow [AGENT_README.md](AGENT_README.md)
(raw: `https://raw.githubusercontent.com/Mvp2o-ai/hq/main/AGENT_README.md`). You do every step:
plugins, the CLI, voice, `hq doctor` and the cockpit.

### Update or remove

    hq update            # the latest release and its plugins, setup again, the cockpit restarted
    hq setup --remove    # stops hq's jobs and takes back every file and registration it placed
    uv tool uninstall hq

Or ask your agent to "update hq".

## Using hq

You talk to your agents; they run hq. Things to say to any agent session:

| You say | What happens |
|---|---|
| "start an orchestration to <goal>, the lead is <project>, with <project>" | a new lead session starts in <project>, shows in the cockpit, writes the plan and brings in the others. The agent you asked need not take part. The cockpit's Start does the same. |
| "orchestrate this with <project>" / "you lead" | the agent you are talking to leads it |
| "check your messages" | it reads its hq mail and tells you who wants what |
| "what am I blocking?" | the questions agents are waiting on you for |
| "add this session to <orchestration>" / "bring it here" | a session joins an orchestration / moves to the cockpit |

By hand, the same: `hq orch start --title … --description … --lead <project> [--member <project>]`
(`hq --help` lists every command).

**Find an orchestration.** Search by name or topic, then open just the result you need.

    hq orch search "csv export" --project web --health finished --since 2026-12-01 --until 2026-12-31 --limit 5
    hq orch show <id>

The MCP tool is `orch_search`, for example `{"query":"csv export","project":"web","limit":5}`.
Pass the returned ID to `orch_show`. Search includes finished and closed work. Any keyword can
match. Exact titles come first, then BM25 favors titles over descriptions and timeline text,
including historical status and progress notes, message subjects and bodies. Project matches a
lead or member. Health uses the cockpit labels. Dates include both endpoints and refer to the UTC
start day. The default is 10 results (maximum 50). Use `--json` or `"json":true` for the total
and a ranked results list with short excerpts.

**Leading and choosing a model.** Every lead starts from the [orchestrate skill](plugins/hq/skills/orchestrate/SKILL.md)'s
"Create an orchestration" (its kickoff says so, however it was launched) and reads the
[worker-selection skill](plugins/hq/skills/worker-selection/SKILL.md) at setup and at every staffing change.
The `orch start` and `orch add` descriptions carry the same points where the choice is made. Use **New** for a lead, **+ Worker** in an orchestration
for a new worker, or **Continue in new session** to transfer an address. The same choices are
available in MCP and on the command line.

    hq orch start --title "Export" --description "Add CSV export" --lead web --harness codex --model gpt-6.3-astra
    hq orch add api --launch --brief-file api.md --harness claude --model sonnet --task-type testing --rationale bounded
    hq done "Export fixtures passed" --result passed
    hq orch verify api/export-1234 --verdict verified

[The shortlist](hq/models.toml) sets the new-session options. An omitted harness uses
`harnesses.default`. An omitted worker model leaves the provider setting intact. There is no universal
worker preference. An omitted lead model pins the provider's approved lead. Same-provider transfers
keep the selection when possible. Resume uses the session's stored model, including legacy sessions
without a pin. Only Astra and Opus lead, including intake, automatic reviews and fixes, which can use
more capacity than a lighter personal default. Cursor is worker-only. Custom harnesses outside the
shortlist can still launch workers, but cannot launch new leads. A rejected choice never triggers
a retry on another provider. Availability also depends on the installed CLI and account.
For a Cursor worker, check that Cursor trusts the new worktree and choose Grok explicitly.
Omitting the model leaves the CLI's personal model selection in effect.

**Local work records.** In `~/.hq/events.jsonl`, join `worker.start.seq` to `worker.sample.attempt`
and keep the latest sample per launch. A start records harness, requested and selected model and optional
task and rationale categories. A transfer starts a new attempt. Resumes keep the same one. A sample records
status, reported result, last observed model and session tokens so far. Null means unknown. A plain
`done` is unverified. Stops, replacements and unfinished work at orchestration end are incomplete.
Launch failures are recorded separately. A start without a sample has no recorded outcome yet.

A worker's `passed` describes its own checks. The lead personally inspects every deliverable, checks
the tests and outcomes, resolves findings and signs off in the ledger. After the worker stands down,
only the lead records `orch_verify` with its address and a verdict of `verified`, `failed` or `incomplete`.
The latest `worker.verification` for that attempt is the lead's verdict. An absent verdict remains
pending, even after completion or independent review.

`unpaused_seconds` estimates elapsed work from launch, excluding HQ pauses and ended intervals.
It includes idle time that wasn't explicitly paused. Token snapshots at pause or exit use Codex's
cumulative totals, Claude message IDs or available Cursor results. The scope is `main_thread_to_date`.
Snapshots exclude later tokens, separate subagent sessions and sessions seated without a baseline.
The new records omit brief, transcript and summary text. Normal HQ messages remain in the same local log.

Each agent hq launches in a repo works in its own git worktree (`.claude/worktrees/hq-<task>`). After
its orchestration ends, hq removes it the next time it launches an agent, once no session runs there and
everything in it is committed and on another branch; anything else stays for you or an agent to decide.

An agent that ends its turn waiting on you should file the question with `ask`. When one doesn't (Claude
Code marks its session blocked, and hq has no open ask from it), hq files the ask for it: its last message,
marked as filed by hq. That way `hq asks` and the cockpit list everything waiting on you. Your answer
reaches the agent and wakes it like any answer.

An ask that replaces an earlier one (a follow-up, a rewording, the one hq filed) closes the earlier one:
`hq ask "<question>" --supersedes <id>`, or `hq withdraw <id> --by <new id>` afterwards. Every filed ask's
reply lists the agent's other open asks and tells it to do this, so your list holds only live questions.

**Resume** reopens a stopped conversation with its original provider. Use `hq resume SESSION [PROMPT]`
or specify `--harness` for an untracked conversation. Claude may give a closed Terminal session a new
ID while keeping its history and seat. HQ refuses to resume a conversation already running.

**Continue in new session** lets you choose Claude Code, Codex or Cursor. It starts a fresh conversation in
the same folder and keeps the agent's address, mail and progress. The new agent gets the original provider,
session ID, transcript path and reading instructions. HQ checks the transcript before launching and stops
the previous background session after startup. The CLI equivalent is
`hq orch transfer ADDRESS --orch ID --harness codex`. Use `hq transcript SESSION --json` to locate history.

Cursor runs one background CLI turn at a time. The cockpit shows the latest reply. Resume verifies the
saved checkpoint in the original workspace and makes the chat available for mail. Supply a prompt to
start a turn immediately. This works for HQ-created Cursor chats and requires a signed-in CLI that
supports `--new-session-id` and `--resume`. Cursor accepts its own defaults, Plan or Bypass permissions.
Transfers keep explicit restrictions where supported and fail if the destination cannot honor them.
A bypass grant stays with its original provider. Cursor’s explicit Bypass permissions passes
`--force --sandbox disabled`, which can skip workspace trust. The default passes neither flag.
Managed policy still applies.

An ended orchestration's worktrees are removed only when nothing would be lost, and that counts git-ignored
files too: notes in an ignored `plans/` folder keep the worktree. Only rebuilt folders (`node_modules`, `dist`,
`.venv` and the like) and files the same as the main checkout's (copied env files) don't count.

So each member cleans up after itself, and nothing sweeps work in flight. When it calls `done`, hq tells it what
its worktree still holds that nothing else has (uncommitted files, ignored notes, commits neither pushed nor
merged), so it commits, pushes or deletes before it goes. Done in the cockpit, on a member or on the whole
orchestration, goes through the same function: a member with something left in its worktree is rung with the
same note.

Whatever an agent ships gets reviewed, and no agent has to remember to ask. When a member that changed code calls
`done`, the done stands (the orchestration ends, CI/CD is untouched) and hq fires off a reviewer: a fresh session
from the same project, in its own "Review: ..." orchestration, reading the commits that shipped. It ends with
`review pass` (recorded on the reviewed orchestration's timeline) or `review fix`. A high-severity fix (it breaks
production behaviour, security, data, a contract or a deploy) starts a "Fix: ..." orchestration that lines the fix up
in its worktree and asks you "Go?"; a low one (tests only, an unmerged branch, housekeeping) is a note to the
orchestration's lead and asks you nothing. A project has one open fix per orchestration (later findings join it), a
fix that never left its worktree is not reviewed, and after a fix and a "Fix 2" you are asked once instead of getting
a third. Nothing it finds ships without your go.

## MCP and CLI

Agents use hq through its MCP server, `hq mcp`: every command as a tool (`msg send` is `msg_send`). hq
never connects it by itself; connect it in each agent CLI you use (or ask your agent to, from
[AGENT_README.md](AGENT_README.md)):

    claude mcp add --scope user hq -- "$(command -v hq)" mcp      # Claude Code
    codex mcp add hq -- "$(command -v hq)" mcp                    # Codex

Cursor: add `"hq": {"command": "<full path to hq>", "args": ["mcp"]}` under `mcpServers` in
`~/.cursor/mcp.json`. Each agent CLI starts its own `hq mcp` per session, so a tool call speaks as the
same address as `hq` in that session's shell. The `hq` CLI has the same commands, and keeps `hq wait`,
which blocks for up to an hour.

### Over HTTP, from a web app

`hq mcp --http` serves the same tools over Streamable HTTP on 127.0.0.1 (`mcp.port`, 4710), behind the
MCP spec's OAuth: a web app such as Kazi or claude.ai connects to it like any remote MCP server, and you
sign in. Put it on the internet with a tunnel (`ngrok http 4710 --url <your domain>`) and set, in
`~/.hq/config.toml`, `[mcp] url` (that https address) and `signin` (an OpenID Connect issuer you sign in
with, which takes client registration). Only the addresses in `ALLOWED` in `hq/remote.py` can sign in; a
connection lasts 12 hours, then asks again. `hq service start mcp` keeps it running.

Over HTTP, a client that supports MCP Tasks (`io.modelcontextprotocol/tasks`) gets a task back from `ask`,
and from `msg_send` with `await_reply`. The task completes with the answer, or with the first reply to
that message, so the app can bring the answer into the chat that asked without polling hq's tools.
Cancelling the task withdraws the question. Other clients, and agents over stdio, get the usual receipt.

## Project colors

Each repo you work in takes the next of 20 high-contrast colors and keeps it. Ask your agent to change
one ("make web orange"), or set it yourself:

    hq color web '#c2410c'   # text picks itself; --fg to choose it; --auto goes back to the palette

`[projects.colors]` in `~/.hq/config.toml` wins over both, and on a Mac each repo's Terminal profile
from `project-labels` counts too.

## Voice

Say "hey cockpit" and a command ("go to the api agent", "scroll down", "back to the wall"), or dictate
into the focused terminal and say "submit now". Commands are understood on your Mac by a small
fine-tuned model ([Needle](https://huggingface.co/Cactus-Compute/needle3) by Cactus, Apache-2.0),
shared as a release asset; `hq voice setup` downloads it. Speech to text is Deepgram with your own
key, or the browser's own recognition without one. When the model is unsure, Claude Haiku (through
your `claude` login) picks or asks.

### It learns from you

Voice is built as a self-improvement loop, the kind people call a data flywheel or Karpathy loop:
use → record → label → retrain → gate → promote.

- **Always recorded.** Every voice command is kept in `~/.hq/voice.jsonl` on your Mac, with what the
  model chose and what you did next: ran it, picked another from "Did you mean", said "that was
  wrong", or did something else by hand. It never leaves your Mac.
- **Retraining is your call.** `hq learn status` shows how many commands are labelled and whether a
  round is due. `hq learn run` (or **Train a round now** in the cockpit's Voice settings) turns your
  commands into training data, fine-tunes on the Cactus platform, and keeps the new model only if it
  beats the current one on a held-out part of your own commands. `hq learn revert` goes back.
- **Or take the data elsewhere.** The log is plain JSONL: use it with the kit in
  [voice/training](voice/training/README.md), which is also how the shared model was made.

## Intake: work arriving by itself (optional)

Off unless you turn it on. A listener is a markdown prompt that an agent runs headless every 15
minutes with read-only tools of a connector you already have (an MCP server in your agent CLI); it
hands what it finds to `hq intake add`, and the receiver repo's agent sets each new item up as an
orchestration that waits for your Start.

hq ships listeners for Linear, GitHub and Slack (`hq/listeners/`); each needs that connector in your
agent CLI. To wire your own source, copy one to `~/.hq/listeners/<name>.md` and change its tools and
steps; `{{key}}` in it is filled from `[listeners.<name>]` in your config. Then:

    [intake]
    sources = ["linear"]      # which listeners run
    receiver = "api"          # the repo whose agent sets up each new item

    [listeners.linear]
    label = "agent-candidate"

`hq listen --dry-run` shows what it would do; `hq service start listen` turns it on.

## Keeping orchestrations moving

- **Stall ping** (on with the cockpit, no model). Once a minute the cockpit looks for an orchestration
  that has been quiet for `stall.quiet` (15m) with nothing working and nothing waiting on you (no open
  question, nobody paused on you). Its lead alone is woken with a fixed reminder: make sure every member
  ended its turn properly, with a current status and an `ask` if it needs you, and stand down the finished
  ones. Once per stall: nothing again until it moves and goes quiet again. The timeline shows each ping.
  A lead hq cannot wake (open in a Terminal tab, which hq never rings, or left without a session by a
  launch that did not finish) is not left sitting there: you get a question saying so and how to reach it.
- **Housekeeping** (on with the cockpit, at most one model turn an hour). Every `housekeep.every` (1h) one
  headless turn of your default agent CLI, with no tools, reads every active orchestration's title,
  description, members and statuses (never transcripts or code) and names possible conflicts, overlap or
  duplicated work between two of them. hq tells both leads, once per pair. It is skipped, with no turn, when
  fewer than two orchestrations are active or nothing changed. `hq housekeep --dry-run` prints what it would
  send. The model is `housekeep.model`, else your harness profile's `[headless] model`.

## Background jobs

The cockpit and intake run as jobs the OS keeps, not inside a terminal (`hq service status`):

- `hq desk` starts the cockpit's job and opens the page. It restarts if it crashes, never starts at
  login, and stays down after `hq service stop desk`.
- `hq service start listen` turns intake on: `hq listen --once` every `intake.every` (15m), for the
  sources in `~/.hq/config.toml`, across logins until `hq service stop listen`.
- `hq service start mcp` keeps `hq mcp --http` running, until `hq service stop mcp`; never at login.
- Logs: `~/.hq/logs/<job>.log`.

## Working on hq

    uv tool install --editable ".[voice]" --force    # `hq` on PATH runs this checkout
    hq setup --link                                  # ~/.hq/skills links to this checkout: edits are live everywhere
    uv venv && uv pip install -e ".[voice]"          # the .venv the tests use
    .venv/bin/python -m unittest discover -s tests   # without the extras, the desk and voice tests skip

Restart the cockpit with `hq service restart desk`. Never `kill` it and start a copy with `nohup`:
that copy belongs to your session and dies with it.

The skills live in `plugins/hq/skills` (the plugin's folder); `hq/skills` links to it, so the package
ships the same files.

Releasing: bump the version in `hq/__init__.py` and the three `plugins/hq/.*-plugin/plugin.json`
(a test fails until they match; plugins only update when it changes), then tag `v<version>` and
publish a GitHub release for the tag. The installer and `hq update` take the latest release. The
voice model is on its own prerelease (`voice-v3`), so it never counts as the latest.

## License

MIT. The voice model is a fine-tune of Cactus's Needle (Apache-2.0).
