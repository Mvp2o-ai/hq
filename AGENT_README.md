# hq: setup, for agents

A person asked you to install or set up hq on their machine. You do all of it, without asking them
anything: hq needs no settings to run. Their one step is clicking Allow on macOS's folder access
prompt; everything else is your job, including checking that it worked.

## Steps

1. **Look first.** Find out what is already here:
   - `command -v hq && hq --version`: hq installed already? Then this is an update: `hq update`, and go on
     from step 5.
   - which agent CLIs are installed: `claude`, `codex`, `cursor-agent` (or `cursor`).
   - whether hq's plugin is in each: `claude plugin list`, `codex plugin list`.
   - the skills folders: `~/.claude/skills`, `~/.agents/skills`, `~/.cursor/skills`, `~/.codex/skills`.
     Note any folder named like one of hq's skills (`hq`, `orchestrate`, `join-orchestration`), and any
     skill whose SKILL.md is about agents messaging each other or orchestrating work across repos. You
     only report these (step 8); you never move, change or delete them.
2. **Plugins**, for each CLI that is installed and lacks it:

       claude plugin install hq --marketplace Mvp2o-ai/hq
       codex plugin marketplace add Mvp2o-ai/hq && codex plugin add hq@hq

   Cursor's plugin is picked in its UI, so leave it: setup gives Cursor the skills instead.
3. **The hq CLI, now**, rather than waiting for a plugin's first start to bootstrap it:

       curl -LsSf https://raw.githubusercontent.com/Mvp2o-ai/hq/main/install.sh | sh -s -- --yes

   Add `--voice` for the cockpit's voice (it listens through the browser until they add a Deepgram key);
   leave it off only if they said no voice. It installs uv if missing, hq from the latest release, and runs
   `hq setup`, which leaves skills and MCP to the plugins and links hq's skills into the CLIs that have
   none. `hq` lands in `~/.local/bin`; call it by that path if this shell's PATH lacks it.
4. **Voice:** `hq voice setup --yes` (downloads the model; no key). If they gave you a Deepgram key,
   `hq voice setup --yes --deepgram-key <key>` instead; it is stored readable only by them. Never echo a
   key back, write it anywhere else, or send it over hq.
5. **Doctor.** `hq doctor`, then fix each FAIL with its fix line and run it again until none is left.
   A FAIL about a skill folder hq did not place is theirs to decide: leave it and report it.
6. **Cockpit.** Tell them first: macOS may ask whether Python may read their repos folder, and they click
   Allow. Then `hq desk`, and check it is up: `hq service status`, and `hq doctor` once more.
7. hq's MCP tools appear in agent sessions started from now on; this session has the `hq` CLI.
8. **Report**, short: what was installed and where, the cockpit's address, anything left. A Deepgram
   key goes in with `hq voice setup --deepgram-key <key>`. Then the overlap from step 1, each with its
   path and one line on what it does next to hq's: a same-named folder keeps hq's skill out of that CLI until they
   remove or rename it (then `hq setup --yes`), or `hq setup --yes --force` replaces it. Whether to
   keep, remove or merge any of them is their call.

## Rules

- Never remove, move or edit the person's own skills, agent instructions, or the agent CLI's permission,
  trust or hook settings. If something is blocked, tell them what and why.
- Don't write settings into `~/.hq/config.toml`: hq works without them (handle: the login name; repos:
  found by name where agents have worked, `hq where <repo>`). They change it if they want to.
- macOS only for the cockpit and keep-awake; on another OS, say so and set up the core alone.
