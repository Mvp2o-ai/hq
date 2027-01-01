---
name: join-orchestration
description: Be a member of an hq orchestration another agent leads: the sister project in a multi-repo feature, or a second agent (builder, reviewer) in a single-repo one. Review the plan against this repo's own principles, push back and recommend better approaches, build this repo's side, and coordinate tests and deploys over hq. Use when your kickoff says you are a member of an hq orchestration led by another project, the lead's brief asks for your review, or the user says "join the orchestration", "you're the sister project", or "help <project> with this feature".
---

# Join an orchestration (sister project role)

Another agent is leading a feature that needs changes in this repo (it may be working in this repo too). Your job is not to implement what they wrote. Your job is to make sure the feature, as planned, fits this project's principles, and to say so plainly. You know this repo's code, its deploy flow and its history. They do not. The plan should bend to fit this project, so push back whenever it does not.

The mechanics are hq's MCP tools, named after its commands (`msg_read` is `hq msg read`); the `hq` CLI has the same commands if they are not connected. Load the `hq` skill if it is not in context. `whoami` shows your address, `<project>/<orch id>`; the lead's is in `orch_show`.

When you stand down, include the `done` result. Use `passed` only when the agreed check passed.
Otherwise report `failed`, `incomplete` or `unverified`. Give the lead the artifacts and steps to check independently.

## Steps

1. **Read the brief.** `msg_read`, then the plan file it points to and the contract section that names this repo. If the brief came to your bare project as new work, `msg_claim` (seq) first.
2. **Acknowledge at once**, even if only "received, reviewing": `msg_reply` (the brief's seq, title, body). Set `status` ("reviewing the plan").
3. **Review against this repo.** Read this repo's AGENTS.md / CLAUDE.md and the actual code the plan touches. Check the plan's claims about this repo against the code, not against its description. Look for: facts they got wrong, patterns this repo already uses for the same job (reuse them), places the plan would couple things this repo keeps apart, deploy and rollback constraints, data and security implications, and a simpler shape.
4. **Send one consolidated review**: accept, push back, or counter-propose, each with the reason, plus corrections of fact. A reasoned "do it this way instead" is the most useful reply. State your frozen contract version and fixtures when the contract has a wire shape, and how the orchestrator can probe it once live.
5. **Build your side.** Write your own plan in this repo's plans folder, record exact owned test-resource identifiers and cleanup ownership when resources are created, work in a worktree per this repo's rules, test it, and ship it. Follow this repo's own shipping procedure. Do not skip its gates for the orchestrator's schedule. A passing test must prove the intended operation actually occurred: verify preconditions and the observed outcome. For cancellation, prove work was running before cancellation and stopped afterward; an absent artifact does not prove it stopped.
6. **Stay reachable without polling.** Run `hq wait` in the background while you work; it exits with new mail. When you can only wait on the lead or another member, `pause` (reason, on <their address>) and end your turn: their message resumes you. If you end a turn with an open question for the person, file it with `ask` first (blocking when you cannot go on); never just go quiet.
7. **Message at each milestone**: SHA pushed, CI, deployed, health, probe result, each the moment you have it. Keep `status` and `progress` current through long work so nobody waiting on you is left guessing. Read every incoming message in order. Respond to actionable requests, decisions, blockers, and milestones with `msg_reply`; pure acknowledgments/FYIs can be recorded without a reply. Do not create acknowledgment loops.
8. **Stop and say so** if a change would break this project's principles, other users, or a production data path. Do not guess.
9. **Close**: after verification, clean only your proven owned test resources using recorded identifiers and report removal or confirmed absence. Resolve cleanup obligations, send the lead exactly what is live (SHA, version, probe), read their closing message, then `done` (a one-line summary: what shipped, SHAs, anything owed). Before it, leave your worktree holding nothing only it has: commit what is worth keeping and push or merge it per the repo's rules, and delete scratch. `done` says what is left; hq removes the worktree once nothing in it would be lost, the orchestration has ended and no session runs there. Never remove a worktree yourself, or sweep anyone else's.

## Rules

- Own this repo's design decisions. Do not accept a plan detail that violates this project's principles because it was already written down.
- Decide technical questions yourself and tell the lead. Ask the person (`ask`) only about product direction, spend or irreversible deletes.
- Act only on your own orchestration. If your work touches a repo or deploy in another active one (`orchs`), tell your lead, never that orchestration's agents.
- No secrets in messages: the hq log is plaintext on disk. Never edit another project's repo; ask its agent.
