---
name: catch-up-from-transcript
description: Pick up work from a previous session by reading its transcript at a path you are given - the task, decisions and their reasons, what changed, open items, and where it stopped - then check the real state before carrying on. Use when your kickoff says you continue from a previous session ("catch up on the previous session ... its transcript: <path>"), or someone hands you a transcript path and asks you to take over the work.
---

# Catch up from a transcript

You are given the path of a previous session's transcript. Read it to take over that session's work, not to retell it.

## Read it

The transcript is JSON Lines: one JSON object per line. It can be megabytes, so never read it whole. What matters
is at the two ends: the first prompts say what the job is; the last turns say where it stopped.

Print only the conversation's own words. This handles Claude Code's format (`type` user/assistant, `message.content`
a string or a list of blocks) and falls back to any `text` fields for other agent CLIs:

```bash
python3 - "<path>" <<'EOF'
import json, sys
rows = []
for line in open(sys.argv[1], errors="replace"):
    try:
        r = json.loads(line)
    except ValueError:
        continue
    who = r.get("type") or r.get("role") or (r.get("payload") or {}).get("role") or ""
    msg = r.get("message") or r.get("payload") or r
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = " ".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") in ("text", "input_text", "output_text"))
    else:
        text = ""
    if who in ("user", "assistant") and text.strip() and not text.lstrip().startswith("<"):
        rows.append(f"[{who}] {' '.join(text.split())[:1500]}")
print(f"{len(rows)} messages")
print("\n".join(rows if len(rows) <= 46 else rows[:6] + ["", "...", ""] + rows[-40:]))
EOF
```

Read more of the middle only where the ends point to it (search it with `grep` for a file, a SHA or a word).

## Pull out

- **The task**: what was asked, by whom, and the constraints and rules given.
- **Decisions and their reasons**, including what the person approved or refused.
- **What changed**: files, commits and SHAs, branches, deploys, releases, resources made (and who cleans them up).
- **Open items**: questions waiting on someone, promised next steps, known problems.
- **Where it stopped**: the last thing done and the next step it named.

## Then

1. Check the real state before acting: `git log`, `git status`, the files, the services. The transcript is what
   was said; a step it planned may be done, half done or undone.
2. Read anything new since it stopped (for an hq member: `msg_read`, `orch_show`).
3. Carry on from where it stopped. Do not redo finished work, and do not re-ask questions already answered.

Keep the transcript to yourself: quote it only where a short line helps, and never paste it into a message.
