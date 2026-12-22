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
2. **Plugins**, for each CLI that is installed and lacks it:

       claude plugin install hq --marketplace Mvp2o-ai/hq
       codex plugin marketplace add Mvp2o-ai/hq && codex plugin add hq@hq

   Cursor's plugin is picked in its UI, so leave it: setup gives Cursor the skills instead.
3. **The hq CLI** (the plugins bring only the skills):

       curl -LsSf https://raw.githubusercontent.com/Mvp2o-ai/hq/main/install.sh | sh -s -- --yes

   Add `--voice` for the cockpit's voice (it listens through the browser until they add a Deepgram key);
   leave it off only if they said no voice. It installs uv if missing, hq from the latest release, and runs
   `hq setup`, which leaves skills to the plugins and links hq's skills into the CLIs that have
   none. `hq` lands in `~/.local/bin`; call it by that path if this shell's PATH lacks it.
4. **Voice:** `hq voice setup --yes` (downloads the model; no key). If they gave you a Deepgram key,
   `hq voice setup --yes --deepgram-key <key>` instead; it is stored readable only by them. Never echo a
   key back, write it anywhere else, or send it over hq.
5. **Doctor.** `hq doctor`, then fix each FAIL with its fix line and run it again until none is left.
6. **Cockpit.** Tell them first: macOS may ask whether Python may read their repos folder, and they click
   Allow. Then `hq desk`, and check it is up: `hq service status`, and `hq doctor` once more.
7. **Connect hq's MCP server** in each agent CLI installed. It is how agents use hq (the CLI has the same
   commands), and hq never connects it by itself. `hq mcp` is a stdio server; give it hq's full path,
   since an agent CLI may start it without `~/.local/bin` on PATH:

       claude mcp add --scope user hq -- "$(command -v hq)" mcp      # Claude Code
       codex mcp add hq -- "$(command -v hq)" mcp                    # Codex

   Cursor: add `"hq": {"command": "<full path to hq>", "args": ["mcp"]}` under `mcpServers` in
   `~/.cursor/mcp.json` (create the file as `{"mcpServers": {...}}` if it is missing; keep what is there).
   Already connected (`claude mcp get hq`, `codex mcp list`)? Leave it. hq's tools appear in sessions
   started after this one; `hq doctor` says whether Claude Code has it.
8. **Report**, short: what was installed, which CLIs have hq's MCP server, the cockpit's address, anything left. A Deepgram key goes in
   with `hq voice setup --deepgram-key <key>`.

## Rules

- Never remove, move or edit the person's own skills, agent instructions, or the agent CLI's permission,
  trust or hook settings. If something is blocked, tell them what and why.
- Don't write settings into `~/.hq/config.toml`: hq works without them (handle: the login name; repos:
  found by name where agents have worked, `hq where <repo>`). They change it if they want to.
- macOS only for the cockpit and keep-awake; on another OS, say so and set up the core alone.
