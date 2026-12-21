# hq: setup, for agents

A person asked you to install or set up hq on their machine. You do all of it. The person answers one
message of questions and clicks Allow once, on macOS's folder access prompt; everything else is your
job, including checking that it worked.

## Steps

1. **Look first.** Before asking anything, find out what is already here:
   - `command -v hq && hq --version`: hq installed already? Then this is an update: `hq update`, and go on
     from step 5.
   - which agent CLIs are installed: `claude`, `codex`, `cursor-agent` (or `cursor`).
   - whether hq's plugin is in each: `claude plugin list`, `codex plugin list`.
   - `~/.hq/config.toml`, if there is one.
   - the skills folders: `~/.claude/skills`, `~/.agents/skills`, `~/.cursor/skills`, `~/.codex/skills`.
     Note any folder named like one of hq's skills (`hq`, `orchestrate`, `join-orchestration`), and any
     skill whose SKILL.md is about agents messaging each other or orchestrating work across repos. You
     only report these (step 10); you never move, change or delete them.
   - where their repos live: the first of `~/Documents/dev`, `~/dev`, `~/Developer`, `~/code`, `~/src`,
     `~/projects` that holds git repos.
2. **Ask once**, in one message, with what you found as the defaults to confirm: the handle agents address
   them by (short, lowercase; default their login name), the name agents call them, the folder their
   repos live in, and whether they want voice in the cockpit (best with a Deepgram key of their own;
   without one the browser's speech recognition listens). Ask nothing else.
3. **Plugins**, for each CLI that is installed and lacks it:

       claude plugin install hq --marketplace Mvp2o-ai/hq
       codex plugin marketplace add Mvp2o-ai/hq && codex plugin add hq@hq

   Cursor's plugin is picked in its UI, so leave it: setup gives Cursor the skills instead.
4. **The hq CLI, now**, rather than waiting for a plugin's first start to bootstrap it:

       curl -LsSf https://raw.githubusercontent.com/Mvp2o-ai/hq/main/install.sh | sh -s -- --yes

   Add `--voice` if they want voice. It installs uv if missing, hq from the latest release, and runs
   `hq setup`, which leaves skills and MCP to the plugins and links hq's skills into the CLIs that have
   none. `hq` lands in `~/.local/bin`; call it by that path if this shell's PATH lacks it.
5. **Config.** Put their answers in `~/.hq/config.toml`: `handle` and `name` under `[human]`, `root` under
   `[projects]` (setup wrote a starter; edit it, keep the rest). `hq/config.py` lists every setting.
6. **Voice**, if they want it: `hq voice setup --deepgram-key <their key>` (downloads the model; the key is
   stored readable only by them). Never echo the key back, write it anywhere else, or send it over hq.
7. **Doctor.** `hq doctor`, then fix each FAIL with its fix line and run it again until none is left.
   A FAIL about a skill folder hq did not place is theirs to decide: leave it and report it.
8. **Cockpit.** Tell them first: macOS may ask whether Python may read their repos folder, and they click
   Allow. Then `hq desk`, and check it is up: `hq service status`, and `hq doctor` once more.
9. hq's MCP tools appear in agent sessions started from now on; this session has the `hq` CLI.
10. **Report**, short: what was installed and where, their config, the cockpit's address, anything left.
    Then the overlap from step 1, each with its path and one line on what it does next to hq's: a
    same-named folder keeps hq's skill out of that CLI until they remove or rename it (then
    `hq setup --yes`), or `hq setup --yes --force` replaces it. Whether to keep, remove or merge any of
    them is their call.

## Rules

- Never remove, move or edit the person's own skills, agent instructions, or the agent CLI's permission,
  trust or hook settings. If something is blocked, tell them what and why.
- The handle is how every agent addresses them: keep it what they confirmed, not a guess.
- macOS only for the cockpit and keep-awake; on another OS, say so and set up the core alone.
