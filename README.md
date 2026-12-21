# hq

Local agent HQ for this Mac: the message bus (addressed `project/task`), orchestrations, questions,
pause and wake, keep-awake, and the state the CLI Cockpit shows. See `plans/PLAN.md` (local) and
`hq --help`.

    python3 -m unittest discover -s tests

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
