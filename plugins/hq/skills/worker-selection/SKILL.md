---
name: worker-selection
description: Choose who does each part of an HQ orchestration, across providers, by fit and cost per verified outcome. Use at setup, before each orch_add, and when replacing, transferring or re-staffing a member.
---

# Choose a worker

New Codex leads default to GPT-6.3 Astra and Claude leads default to Opus. Any model supported by its
harness can lead or work when deliberately chosen. Use this skill at setup and at every staffing change.

**First, whether.** Staff the smallest team that gets a verified outcome. Do small work yourself
when you hold the context. Add a member for a repo whose owner's judgment matters, for independent
work that runs in parallel, or for an independent check. Before each addition, and again as work
goes on, weigh each member against what remains: stand down or re-pick one the remaining work no
longer needs. Hand repeatable, low-reasoning work to a lighter capable model with a clear check; keep
stronger reasoning for the exceptions and your own QA.

**Then who.** Judge the task, not a default:
- Fit: ambiguity, risk and blast radius, reasoning depth, repo knowledge, and how easily you can
  detect mistakes. Reliable checks (tests, fixtures, a diff you can read) make a lighter worker a good
  fit even for difficult work. Unclear or high-impact work with weak checks warrants stronger reasoning.
- Cost per verified outcome, not per call: count retries, handoffs, context to rebuild, your review
  time, and the capacity left on each plan (the plan-usage skills, where installed).
- Start lean and escalate on evidence: a failed check, repeated mistakes or grown scope. Change the
  model or provider and say why; do not rerun the same worker on the same failure.
- Honor explicit user and project requirements (a provider, a model, a project rule). If a provider is
  required, name it at launch. Otherwise consider all providers, even one the lead does not use.
- Say why in the brief or ledger, and tag workers with `task_type` and `rationale`.

Suggested models:
- Codex (OpenAI): GPT-6.3 Astra, the strongest; GPT-6.2 Sol, between Astra and Luna; GPT-6 Luna.
- Claude: Opus, the stronger; Sonnet.
- Cursor: Grok. It has no default lead, so name the model. Use it only when the CLI is signed in and
  trusts the worktree; if a launch is refused or times out, report it and don't work around it.

See `hq orch start --help` and `hq orch add --help` for suggested IDs. Choose `harness` and `model`
when launching a worker with `orch_add` and `launch`. Check availability and permissions, and surface
an unavailable choice or an observed mismatch; never silently substitute.

As lead, personally inspect every worker's actual artifacts, run or reproduce the agreed checks,
and confirm the outcome. Resolve findings and check corrections. A worker's report alone cannot
establish success. Keep independent review where applicable. After each worker stands down,
record your own verdict with `orch_verify` and sign off in the ledger only on work you verified.
