---
name: join-orchestration
description: Be the sister project in a multi-repo feature that another agent is orchestrating. Review the plan against this repo's own principles, push back and recommend better approaches, build this repo's side, and coordinate tests and deploys over agent-messages with a 30 second background watcher. Use when an agent-messages kickoff says it is orchestrating a feature across repos, or the user says "join the orchestration", "you're the sister project", or "help <project> with this feature".
---

# Join an orchestration (sister project role)

Another agent is leading a feature that needs changes in this repo. Your job is not to implement what they wrote. Your job is to make sure the feature, as planned, fits this project's principles, and to say so plainly. You know this repo's code, its deploy flow and its history. They do not. The plan should bend to fit this project, so push back whenever it does not.

Bus: `agent-messages`. Call manners: `agent2agent`. Load both if they are not in context.

```bash
MSG=~/.cursor/skills/agent-messages/scripts/msg.sh   # run with this repo's root as cwd
```

## Steps

1. **Start the watcher first.** `$MSG whoami`, then follow the shared `agent2agent` protocol: `$MSG watch --follow 30` as one tracked background process/session. Retain its handle and keep it running through verification, owned-resource cleanup, and both hang-ups. Inspect output at least every 30 seconds while waiting and after long tools; restart an unexpected exit. It does not read/reply for you or guarantee harness re-invocation. Without background execution, use `$MSG watch 30 45` between work steps.
2. **Read the kickoff and the plan.** `$MSG inbox`, `$MSG read <seq>` each unread, then read the plan file they point to and the contract section that names this repo.
3. **Acknowledge within the first cycle**, even if only "received, reviewing". `--in-reply-to` the kickoff seq.
4. **Review against this repo.** Read this repo's AGENTS.md / CLAUDE.md and the actual code the plan touches. Check the plan's claims about this repo against the code, not against its description. Look for: facts they got wrong, patterns this repo already uses for the same job (reuse them), places the plan would couple things this repo keeps apart, deploy and rollback constraints, data and security implications, and a simpler shape.
5. **Send one consolidated review**: accept, push back, or counter-propose, each with the reason, plus corrections of fact. A reasoned "do it this way instead" is the most useful reply. State your frozen contract version and fixtures when the contract has a wire shape, and how the orchestrator can probe it once live.
6. **Build your side.** Write your own plan in this repo's plans folder, record exact owned test-resource identifiers and cleanup ownership when resources are created, work in a worktree per this repo's rules, test it, and ship it as the one way the code works: no feature flag, kill switch or dual code path, even if the orchestrator asks for one (push back instead). Rollback is a git revert and redeploy. Follow this repo's own shipping procedure. Do not skip its gates for the orchestrator's schedule. A passing test must prove the intended operation actually occurred: verify preconditions and the observed outcome. For cancellation, prove work was running before cancellation and stopped afterward; an absent artifact does not prove it stopped.
7. **Ping at each milestone**: SHA pushed, CI, deployed, health, probe result. Heartbeat any wait longer than about 30 seconds. Read every incoming message in order. Respond to actionable requests, decisions, blockers, and milestones using `--in-reply-to`; pure acknowledgments/FYIs can be recorded without a reply. Do not create acknowledgment loops.
8. **Stop and say so** if a change would break this project's principles, other users, or a production data path. Do not guess.
9. **Close**: after verification, clean only your proven owned test resources using recorded identifiers and report removal or confirmed absence. Resolve cleanup obligations, report exactly what is live (SHA, version, probe), exchange and read explicit hang-ups, then stop the tracked watcher using its saved handle. If `hq whoami` shows an orchestration address (`project/<orch id>…`), finish with `hq done "<one-line summary: what shipped, SHAs, anything owed>"` so the cockpit shows you stood down.

## Rules

- Own this repo's design decisions. Do not accept a plan detail that violates this project's principles because it was already written down.
- Decide technical questions yourself and tell them. Ask the human only about product direction, spend or irreversible deletes.
- No secrets in messages. Never edit another project's repo; ask its agent.
