---
name: worker-selection
description: Use at HQ orchestration setup and before choosing each worker, across providers.
---

# Choose a worker

Astra or Opus leads. Decide whether another worker would help and how you will verify the output.
Honor the user's and project's provider and model requirements. If a provider is required, name
it explicitly at launch. Otherwise consider all available providers, even when the lead uses a
different one. Consider ambiguity, risk, reasoning needs, capability and how easily you can detect
mistakes. Reliable checks can make a lighter worker a good fit even for difficult work. Use stronger
reasoning when warranted. Reconsider the choice if the scope changes.

- Codex (OpenAI) — GPT-6.3 Astra and Luna.
- Claude — Opus and Sonnet.
- Cursor — Grok for workers only. Choose it explicitly only when the CLI is signed in and
  the worker's worktree is trusted. Grok must never lead.

Use the current IDs in `orch_add` or `hq orch add --help`. Check availability and permissions.
Set `launch`, `harness` and `model`, plus the closest `task_type` and `rationale` tags. Keep details
in the brief. Surface unavailable choices and observed mismatches. Never silently substitute.

As lead, personally inspect every worker's actual artifacts, run or reproduce the agreed checks,
and confirm the outcome. Resolve findings and check corrections. A worker's report alone cannot
establish success. Keep independent review where applicable. After each worker stands down,
record your own verdict with `orch_verify` and sign off in the ledger only on work you verified.
