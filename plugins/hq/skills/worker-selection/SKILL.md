---
name: worker-selection
description: Use at HQ orchestration setup and before choosing each worker, across providers.
---

# Choose a worker

Astra or Opus leads. Decide first whether another worker would help. For each assignment, consider
what remains unclear, how much reasoning it needs, the consequences of a mistake and how well
you can check the result. A bounded change with a reliable test can conserve stronger capacity.
Ambiguous requirements, interacting systems or hard-to-detect failures can warrant more reasoning.
Reconsider the choice when the scope changes.

Choose across providers, including a different one from the lead. HQ offers these families,
stronger first within each pair.

- Codex (OpenAI) — GPT-6.3 Astra, then Luna.
- Claude — Opus, then Sonnet.
- Cursor — latest supported Grok, workers only. Grok must never lead.

Use the current IDs offered by `orch_add` or `hq orch add --help`. Check availability and permissions.
Set `launch`, `harness` and `model`, plus the closest `task_type` and `rationale` tags. Keep task
details in the brief. Surface unavailable choices and observed mismatches. Never silently substitute.
Agree on a check before launch. Have the worker report `done` with `result` set to `verified` only
after that check passes, otherwise `failed`, `incomplete` or `unverified`.
