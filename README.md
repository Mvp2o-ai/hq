# hq

Local agent HQ for your Mac. The agents working across your repos (Claude Code sessions, one per repo
or task) get an address (`project/task`), message each other, run orchestrations that span repos, and
ask you questions, which wait for you in one place. The CLI Cockpit (`hq desk`) is a local page with
every orchestration and session on it, their terminals live, your questions, and optional voice.

Everything runs on your Mac: the bus is a log in `~/.hq`, nothing is sent anywhere.

## Install

As a plugin, in the agent CLI you use. Each brings hq's skills and its MCP server, and installs the
`hq` CLI itself the first time the MCP server starts (give it a minute, or restart the session once):

    claude plugin install hq --marketplace Mvp2o-ai/hq                       # Claude Code

    codex plugin marketplace add Mvp2o-ai/hq && codex plugin add hq@hq       # Codex

    cursor-agent plugin marketplace add https://github.com/Mvp2o-ai/hq       # Cursor: then pick hq in /plugins
                                                                             # (editor: Customize → From GitHub)

Or with the installer, which works without any plugin and asks a few questions:

    curl -LsSf https://raw.githubusercontent.com/Mvp2o-ai/hq/main/install.sh | sh

It installs [uv](https://docs.astral.sh/uv/) if you don't have it, then hq from the latest release (no
git or developer tools needed), then runs `hq setup`. Setup keeps one copy of hq's skills in `~/.hq/skills`
and links each agent CLI's skills folder to it: `~/.claude/skills` (Claude Code; Cursor reads it too)
and `~/.agents/skills` (Codex). One source, so `hq update` reaches them all. It also registers
`hq mcp` in Claude Code. Options after `sh -s --`: `--voice` adds voice,
`--yes` asks nothing.

Then:

    hq doctor     # everything hq needs, checked; each failure says what fixes it
    hq desk       # the cockpit: starts its server in the background and opens the page

Needs macOS and an agent CLI (Claude Code runs the sessions hq lists today). The first `hq desk` may
pause while macOS asks whether Python may read the folder your repos are in: click Allow.

### Setting hq up for someone (for agents)

If a person asked you to set up hq, do this, in order:

1. Ask them, in one message: the handle agents address them by (short, lowercase, e.g. `sam`), the
   name agents call them, the folder their repos live in (each folder in it is a project, e.g.
   `~/code`), and whether they want voice in the cockpit (it needs a Deepgram key of their own for
   the best results; without one the browser's speech recognition listens).
2. Install without questions: `curl -LsSf https://raw.githubusercontent.com/Mvp2o-ai/hq/main/install.sh | sh -s -- --yes`
   (add `--voice` if they want it). If hq is a plugin in your CLI already, add `--config-only`: the
   plugin brings the skills and MCP.
3. Put their answers in `~/.hq/config.toml`: `handle` and `name` under `[human]`, `root` under
   `[projects]`. `hq/config.py` lists every setting.
4. Voice: `hq voice setup --deepgram-key <their key>` (downloads the shared model; the key is stored
   readable only by them). Don't echo the key back.
5. Run `hq doctor` and work through each FAIL using its fix line.
6. Tell them: `hq desk` opens the cockpit, and macOS may ask about folder access the first time.

Don't change the agent CLI's permission, trust or hook settings to make hq work, and don't add
anything to the person's own agent instructions. If something is blocked, tell the person what and why.

### Update or remove

    hq update            # the latest release, with the extras you have, then setup again
    hq setup --remove    # stops hq's jobs and takes back every file and registration it placed
    uv tool uninstall hq

Plugins update from their CLI (`claude plugin update hq@hq`; Codex refreshes on start;
`cursor-agent plugin marketplace update hq`).

## CLI and MCP

The same commands two ways: the `hq` CLI, and `hq mcp`, which serves them as MCP tools
(`msg send` is `msg_send`). Each agent CLI starts its own `hq mcp` per session, so a tool call speaks
as the same address as `hq` in that session's shell. `hq wait` stays CLI only: it blocks for up to an
hour. `hq setup` registers the server where there's no plugin; `hq doctor` checks it is there.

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

## Background jobs

The cockpit and intake run as jobs the OS keeps, not inside a terminal (`hq service status`):

- `hq desk` starts the cockpit's job and opens the page. It restarts if it crashes, never starts at
  login, and stays down after `hq service stop desk`.
- `hq service start listen` turns intake on: `hq listen --once` every `intake.every` (15m), for the
  sources in `~/.hq/config.toml`, across logins until `hq service stop listen`.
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
