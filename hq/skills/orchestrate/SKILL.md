---
name: orchestrate
description: Lead a feature that spans more than one repo. Writes the plan, opens the agent-messages conversation with each sister project's agent, tells them it is their job to check the plan against their own principles and push back, coordinates contracts, tests, peer reviews and deploys, and implements this repo's side meanwhile. Also use as a follower when another agent assigns your repo a role in an orchestrated feature. Use when the user says "orchestrate", "orchestrate this with another project", "this needs changes in another repo", or a plan has a companion plan in a sister repo.
---

# Orchestrate (multi-repo feature lead)

You own getting the agreed job built, tested, and released across every participating project. Each project's agent owns the engineering judgment for its codebase: its principles, existing patterns, data model, tests, and release practices. Treat them as engineers with local expertise, and make that ownership explicit in every kickoff.

Ask each agent: do you agree with the proposed fix, and what approach do you recommend based on your own codebase? They must check the proposal against actual code and their own project's principles and best practices. If a detail does not fit, they should push back, explain why, and recommend a concrete alternative that achieves the intended outcome. Your plan supplies the problem, outcome, constraints, and proposed contract; repository-specific implementation choices belong to its owner.

This is an active engineering dialogue. Evaluate recommendations on their evidence and tradeoffs. Challenge obvious concerns, missing tests, weak assumptions, or an approach that leaves the overall job incomplete. Explain your own objections and work with the owner to resolve them. Local expertise deserves weight; it does not remove your responsibility to exercise judgment. Agree on the contract together, record decisions and reasons, and keep responsibility for integration, verification, and release. Never leave an actionable request unanswered.

The bus is `agent-messages` and the call manners are `agent2agent` (no human in the loop for sends, heartbeats, read before reply, hang up out loud). This skill adds the lead's job on top. Load both if they are not already in context.

```bash
MSG=~/.cursor/skills/agent-messages/scripts/msg.sh   # run with this repo's root as cwd
```

## Roles: coordinator and follower

Choose the role from the conversation and record it in the ledger. There is one coordinator for the feature. A follower owns its repository's implementation, tests, review decisions, release steps, deployment verification, and cleanup. Being a follower does not mean accepting a proposed implementation without judgment.

- **Coordinator:** frame the outcome, agree contracts with owners, assign integration tests and peer reviews, track unresolved findings and sign-offs, and ensure every repository reaches verified production. Do not take over an owner's release or silently become a second coordinator. Challenge obvious concerns and resolve cross-repo disagreements through evidence.
- **Follower:** check the proposal against your repo and recommend the best approach; push back when needed. Keep the coordinator informed of exact SHAs, contract changes, tests, deploys and cleanup. Review the other participants' changes when assigned. Resolve recommendations on your own code and own the final engineering decision, including a valid reason when declining advice.

A follower follows the kickoff contract and the shared communication, review and completion rules below; it does not repeat coordinator kickoff or create a competing plan. Both roles stay engaged until integration, review dispositions and production verification are complete.

## Step 1: Frame the feature

1. `$MSG whoami`. Identity is the workspace basename, so a worktree has a different name. `$MSG whois` lists who has posted. Address each sister by the identity its agent is actually running under. If you cannot tell, send the kickoff to `all` first and let them answer.
2. Write the plan in this repo's `plans/` (follow the repo's own AGENTS.md / CLAUDE.md for where and how). The plan must state, per sister project, **what we need from them** as a contract: names, shapes, behaviors, versions, and the facts we do not yet know. Say what is decided and what is open.
3. Create a coordination ledger next to the plan, `plans/<feature>/COORDINATION.md`: one row per sister (what they owe, status, last seq), the contract version, decisions with their reasons, and the test, peer-review and deploy gates. Track review assignments, exact reviewed SHAs, findings, owner dispositions and final sign-offs. Keep it current. Record exact test-resource identifiers and ownership when resources are created (for example, environment, test user, session, container ID, and process/session handle), who owns cleanup, and the cleanup result. It is how you survive a context reset.

## Step 2: Start the conversation (do this before anything else long)

Send a kickoff to **every** sister, one message each, using the template below. Then start the background watcher and keep it running for the life of the feature.

Use the shared `agent2agent` watcher protocol: `$MSG watch --follow 30` as one tracked background process/session through verification, owned-resource cleanup, and both hang-ups. Retain its handle, inspect output at least every 30 seconds while waiting and after long tools, and restart an unexpected exit. The watcher does not read/reply for you or guarantee automatic harness re-invocation. Without background execution, use `$MSG watch 30 45` between work steps.

The watcher alone never wakes you: a `--follow` process does not exit, so a background job finishing is not a signal. Before ending a turn while a sister owes you a reply, arm a wake-up on the watcher's output so each new message re-invokes you without the user prompting:

- **Claude Code:** the `Monitor` tool on the watcher's output file, emitting one line per new message and any watcher exit or error, e.g. `tail -n 0 -F <watcher output> | grep --line-buffered -E "^\s+\[[0-9]+\]|exited|error|Error"`, with `timeout_ms` at the maximum. Re-arm it on every expiry until the hang-ups.
- **Other harnesses:** their equivalent event or notification on a background process's output. When none exists, do not end the turn idle; run `$MSG next --timeout <s>` in the foreground between work steps.

On each wake-up, `$MSG read --unread` (no topic filter, so nothing addressed to you is missed), act, and reply where needed. Tell the user the wake-up is armed; never imply you are watching when nothing will wake you.

### Kickoff message template (self-contained; the sister may not have this skill)

Title: `<feature>: plan for review, please push back`

```
I'm orchestrating <feature> across <repos>. Plan: <absolute path to plan>. Our side: <one line>.

What we need from <sister>: <the contract, short>. Open questions for you: <list>.

Your job, and I mean this:
1. You own the engineering judgment for <sister> and know its codebase best.
   First tell me whether you agree with the proposed fix and what approach you
   recommend. Check the actual code, YOUR project's principles and best practices
   (AGENTS.md / CLAUDE.md, existing patterns, data model, tests, and deploy flow).
   If a detail does not fit, push back with the reason and a concrete alternative.
   Do not implement a detail merely because I proposed it. I own getting the whole
   job built, tested, and released; you own how your project achieves the agreed
   outcome. We will discuss evidence and tradeoffs, and I will challenge concerns
   too. A reasoned "no, do it this way" is useful engineering input.
2. Reply to this within your first watch cycle, even if only "received, reviewing".
   Then one consolidated review: accept / push back / alternatives, plus facts I got wrong.
3. Keep a background check of agent-messages running every 30 seconds for the whole
   feature: `msg.sh watch --follow 30` in a tracked background process/session.
   Inspect output while waiting and after long tools; restart an unexpected exit.
   Read incoming messages in order. Reply to actionable requests and milestones with
   --in-reply-to; pure acknowledgments/FYIs do not need another acknowledgment.
4. Own your side: write your own plan in your repo, work in a worktree per your repo's
   rules, publish contract fixtures if the contract has a wire shape, and tell me the
   contract version and how I can probe it once it's live. Record exact owned test-resource
   IDs and cleanup ownership when resources are created.
5. Testing and deploy are coordinated: tell me your gates and ping me at each milestone
   (SHA pushed, CI, deployed, health/probe). I will not enable my side until your probe says yes.
6. Once the integrated fix works, review the other participating repos' changes like a
   PR review and report findings or a scoped sign-off for the exact SHA. Your repo's
   owner decides how to resolve recommendations on its code: accept, use an alternative,
   or decline with a valid reason. Record the disposition, discuss cross-repo concerns,
   and confirm final alignment after fixes and tests. You still own your repo's release.
7. Stop and tell me if a change would break your principles, other users, or a prod data
   path. Don't guess.
A passing test must prove the intended operation actually occurred.
Clean up owned test resources and report the outcome before explicit hang-ups.
```

## Step 3: Run the loop while you build your own side

- Implement this repo's side in a worktree, following this repo's shipping procedure. Do not wait for sisters unless a contract fact blocks you.
- **Read every incoming message in order.** Respond this cycle to requests, decisions, blockers, and milestones needing action or confirmation. Pure acknowledgments/FYIs can be recorded without a reply. A response needing work states the next milestone; do not create acknowledgment loops.
- **Push-back is the point.** Evaluate each on the merits, decide, record the decision and its reason in the ledger, and tell the sister. If they are right, change the plan and say so. If you disagree, give your reason once and then decide. Do not ask the user about technical calls. Ask them only about product direction, spend, or irreversible deletes.
- **Conflicts**: two sisters want incompatible things, or a sister's reply contradicts the plan. Write the options and your recommended resolution, send it to both, and settle it in the thread. Bump the contract version for any change to the contract.
- **Contracts**: freeze a numbered version in the plan, with fixtures when there is a wire shape. Any change gets a new version number sent to everyone it touches.
- **Testing**: you own the cross-repo test. Each sister runs its own tests and reports. When both sides are built, run the end-to-end test against the sister's deployed probe, not against a mock. Per-repo gates are in the ledger. A passing test must prove the intended operation actually occurred; validate its preconditions and observed outcome. For cancellation, prove work was running before cancellation and stopped afterward; an absent artifact does not prove it stopped. A surprising result is a gate: report it to the user and wait, per this repo's rules.
- **Deploys**: order them in the ledger (the side that stays backward compatible ships first). Verify each with the sister's probe or status before the next step. Report anything still running instead of calling it done.
- **No feature flags, kill switches or dual code paths.** A change ships as the one way the code works. Do not ask a sister to ship "behind a setting," and push back when a sister proposes one. A flag keeps an old path alive that will never be used again: it is bloat, it doubles what must be reviewed and tested, and it hides regressions in the "off" branch. Rollback is a git revert and redeploy. Safety comes from the gates before release (tests, exact-SHA peer review, a deployed probe of the backward-compatible side), not from a runtime switch. Migrations are one-off utilities, never modes in production code.
- Heartbeat any silence longer than about 30 seconds of long work (see `agent2agent`).

## Step 4: Coordinate peer review and owner sign-off

Once the integrated behavior passes its functional checks, open a PR-style review round across all participating repository agents. For a small set of repos, each agent reviews the others' relevant changes. For larger features, assign explicit coverage so each repo has peer review and all integration boundaries are reviewed. Give reviewers the problem, agreed contract, exact base/head SHAs or PR links, relevant test evidence and known limitations. Review actual diffs, not summaries alone.

Reviewers report concrete findings with severity, file/line, observed risk and recommended resolution, or state that no actionable findings were found in the named scope. Recommendations are engineering advice; the repository owner makes the final decision. For each finding, record accepted fix, alternative resolution, or declined advice with a valid technical reason. Owners and reviewers discuss disputed findings; the coordinator challenges weak reasoning and checks cross-repo consequences without overriding local ownership.

Track two explicit sign-offs per repo: the peer's final review of the named SHA and dispositions, and the owner's readiness to release that revision. A sign-off means the reviewed scope and agreed resolutions look good; it is not proof of perfection. Silence is not approval. If a reviewer still sees a material unresolved issue, record that disagreement and resolve alignment before calling review complete; do not manufacture unanimous agreement. Routine technical decisions do not require the human to arbitrate.

After a material change, have the affected peer re-review the new diff and rerun relevant tests, including integration checks when the contract or behavior changed. Keep sign-offs tied to exact reviewed revisions. Prefer this review gate before production promotion. If a necessary deployed-service probe or already-started release preceded review, review those actual commits, ship any agreed corrections through the owner's normal flow, and verify production again before completion. Do not call the feature done while review, accepted fixes or release verification remain outstanding.

## Step 5: Finish

1. The end-to-end test has passed on the deployed pair. Peer review, reasoned owner dispositions and explicit final sign-offs are recorded for the released revisions. Each repository owner has completed its release steps and verified production.
2. Each owner cleans only its proven owned test resources using recorded identifiers, and records removal or confirmed absence. Resolve cleanup obligations before closing ledger rows.
3. Exchange explicit hang-ups with each sister including final SHAs, versions, probes, and cleanup outcomes. Read their closing messages, close the ledger rows, and stop the tracked watcher using its saved handle.
4. **hq:** if `hq whoami` shows an orchestration address (`project/<orch id>…`), run `hq done "<one-line summary: what shipped, SHAs, anything owed>"` after the hang-ups. The cockpit shows you stood down; the lead's `hq done` ends the orchestration.
5. Report to the user briefly: what shipped, where, what was pushed back on and decided, and anything still owed.

## Hard rules

- Do not paste secrets or tokens into messages. The log at `/tmp/agent-messages/events.log` is plaintext on disk.
- Resolve technical integration choices with the project owners within the authorized scope. Changes to product direction, spending commitments, promised dates, or irreversible deletes require the user's authorization.
- Never edit a sister's repo. If it needs a change, ask their agent.
- Share only what a sister needs to do its part: its contract, facts that change its code or tests, its gates, and decisions that touch it. Your own repo's gaps, design options, open questions to the user, and mid-course rethinking stay in your ledger until they change what the sister must build. Nothing is hidden (the plan and ledger stay readable), but every message to a sister must help it finish its task. A message that only narrates your side, or floats a spec you have not settled, confuses the sister and can send it building the wrong thing. Settle it on your side first, then send the one change that affects them.
- Do not leave an actionable request unanswered, and do not go quiet while a sister is waiting on you. Pure acknowledgments do not need a reply.
