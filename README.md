# hq

Local agent HQ for this Mac: the message bus (addressed `project/task`), orchestrations, questions,
pause and wake, keep-awake, and the state the CLI Cockpit shows. See `plans/PLAN.md` (local) and
`hq --help`.

## Install

    uv tool install "hq[desk] @ git+ssh://git@github.com/Mvp2o-ai/hq.git"     # [voice] adds voice
    hq setup          # ~/.hq, a starter config.toml, hq's skills and its MCP server in each agent CLI it finds
    hq doctor         # everything hq needs, checked; each failure says what fixes it

Upgrade: `uv tool upgrade hq`, then `hq setup`. `hq setup --remove` takes back everything it placed.

The core is standard library only (Python 3.11+); `desk` adds the cockpit's packages, `voice` adds
Cactus. Settings live in `~/.hq/config.toml` (see `hq/config.py`).

## CLI and MCP

The same commands two ways: the `hq` CLI, and `hq mcp`, which serves them as MCP tools
(`msg send` is `msg_send`). Each agent CLI starts its own `hq mcp` per session, so a tool call speaks
as the same address as `hq` in that session's shell. `hq wait` stays CLI only: it blocks for up to an
hour. `hq setup` registers the server; `hq doctor` checks it is there.

## Working on hq

    uv tool install --editable ".[voice]" --force    # `hq` on PATH runs this checkout
    hq setup --link                                  # the agent CLIs read the skills from this checkout
    uv venv && uv pip install -e ".[voice]"          # the .venv the tests use
    .venv/bin/python -m unittest discover -s tests   # without the extras, the desk and voice tests skip

## Background jobs

The cockpit and intake run as jobs the OS keeps, not inside a terminal (`hq service status`):

- `hq desk` starts the cockpit's job and opens the page. It restarts if it crashes, never starts at
  login, and stays down after `hq service stop desk`.
- `hq service start listen` turns intake on: `hq listen --once` every `intake.every` (15m), for the
  sources in `~/.hq/config.toml`, across logins until `hq service stop listen`.
- Logs: `~/.hq/logs/<job>.log`.

Working on hq: restart the cockpit with `hq service restart desk`. Never `kill` it and start a copy
with `nohup`: that copy belongs to your session and dies with it.

On a Mac with the repo under `~/Documents`, the first start may wait on macOS asking whether Python
may read the Documents folder.
