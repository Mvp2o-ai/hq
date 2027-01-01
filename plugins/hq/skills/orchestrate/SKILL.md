---
name: orchestrate
description: Lead an hq orchestration, in one repo or across several. The place to start when creating an orchestration: turn the outcome into clear assignments, staff the smallest capable team, brief members so their repo knowledge and pushback count, keep review independent, verify the work yourself and release it. Use it again when adding, replacing or transferring a member, or taking over as lead. Also use as a follower when another agent assigns your repo a role in an orchestrated feature. Use when the user says "orchestrate", "start an orchestration", "you lead", "orchestrate this with another project", "this needs changes in another repo", or a plan has a companion plan in a sister repo.
---

# Orchestrate (lead an orchestration)

## Create an orchestration

Lead like a head doctor with specialists. You hold the broader context and the stronger reasoning.
Each member usually knows its own repo and its constraints better. You own the combined outcome;
each member owns how its part is done.

1. **Distill the job** before staffing, into the plan every brief draws from: the outcome and why it
   matters, the boundaries (scope, what must not break, who decides what), the evidence of success
   (which check, run by whom), and the dependencies and their order.
2. **Staff the smallest useful team** with the `worker-selection` skill: read it now and again at every
   staffing change, and reassess the team against what remains as the work goes on. Judge cost per
   verified outcome, not price per call.
3. **Brief for judgment.** Each brief gives the outcome and why, the member's part and contract, its
   boundaries, the evidence you will check, its dependencies, and the facts it needs (paths, SHAs,
   decisions). Leave out what it does not need. Ask it to push back early and propose a better approach
   from its own code and principles.
4. **Lead, don't relay.** Resolve conflicts on evidence, remove blockers and weigh impact across systems.
   Let members settle contract details with each other directly on hq; don't pass every message or redo
   their work.
5. **Keep review independent.** The reviewer did not write the work. Give it the diff and the
   contract, not your conclusion. Use a different model or provider when the risk warrants it.
6. **Verify it yourself.** Before accepting or releasing work, inspect the actual artifacts, run or
   reproduce the checks and confirm the outcome. Check reviewers' findings against the work too. A
   worker's own report is not enough. After each worker stands down, record `orch_verify` (address,
   verdict `verified`, `failed` or `incomplete`) before your own `done`, and record gaps honestly.
7. **Escalate only what is the person's** (product direction, spend, promised dates, irreversible
   deletes): `ask` with your recommendation, the tradeoffs and one short question.
8. **Main frames, teams execute.** A session that coordinates across orchestrations (such as the
   person's main session) frames outcomes and starts leads with `orch_start` (lead); it is not a
   member. The lead is the feature's coordinator (Roles, below); it and its members own execution and
   report up through `status`, `progress` and `ask`.

**Staffing later, replacing or taking over** (`orch_add` mid-flight, `orch_seat` with replace,
`orch_transfer`, or a lead taken over): the new session never saw the original kickoff. Read the plan,
the ledger and `orch_show`, reassess what remains and who already covers it, re-pick with
`worker-selection`, and brief it with the current state: decisions, SHAs, open findings, what is owed.

A member can be another repo's agent (a sister) or a second agent in this repo; "sister" below means
either.

You own getting the agreed job built, tested, and released across every participating project. Each project's agent owns the engineering judgment for its codebase: its principles, existing patterns, data model, tests, and release practices. Treat them as engineers with local expertise, and make that ownership explicit in every kickoff.

Ask each agent: do you agree with the proposed fix, and what approach do you recommend based on your own codebase? They must check the proposal against actual code and their own project's principles and best practices. If a detail does not fit, they should push back, explain why, and recommend a concrete alternative that achieves the intended outcome. Your plan supplies the problem, outcome, constraints, and proposed contract; repository-specific implementation choices belong to its owner.

This is an active engineering dialogue. Evaluate recommendations on their evidence and tradeoffs. Challenge obvious concerns, missing tests, weak assumptions, or an approach that leaves the overall job incomplete. Explain your own objections and work with the owner to resolve them. Local expertise deserves weight; it does not remove your responsibility to exercise judgment. Agree on the contract together, record decisions and reasons, and keep responsibility for integration, verification, and release. Never leave an actionable request unanswered.

The mechanics are `hq` (load the `hq` skill if it is not in context). This skill adds the lead's job on top.

## How hq carries the conversation

- **Addresses.** Starting the orchestration makes you `<your project>/<orch id>`; each member is `<project>/<orch id>` (a second agent from one project: `<project>/<orch id>.<name>`). `whoami` shows yours. `@<orch id>` reaches every member.
- **Tools.** Use hq's MCP tools, named after its commands (`msg_send` is `hq msg send`; flags are arguments: `--brief-file` is `brief_file`). `hq wait` is the one you run in the shell, in the background. Without the tools, the `hq` CLI has the same commands.
- **Messages.** `msg_send` (to, title, body; file for a long body). `msg_read` returns your unread mail in order and marks it read. Answer a specific message with `msg_reply` (seq, title, body): it goes to the sender's full address, and hq refuses a reply to a message you have not read.
- **Waiting.** Run `hq wait` in the background while you work: it exits 0 with new mail, or 2 at the orchestration's max wait. When your only work left is waiting on someone, `pause` (reason, on <address>) and end your turn: mail to you resumes your session, so nothing has to poll. The same holds for every member, so a message to a stopped or idle member wakes it, unless it was stood down.
- **Stopping a member.** `orch_stop` (its address, summary) halts it and keeps it halted. Use it for a duplicate, or for one that must not go on: its session is stopped through Claude Code and it is stood down, so no message or wake brings it back. Never kill its process: Claude Code restarts a killed background session. To take it off the orchestration altogether (it should never have been in it, or its part is gone), `orch_remove`: stopped the same way, and off the gauge, the cards and @orch mail.
- **What the person sees.** The cockpit and `orchs` show each member's `status` line, `progress` and questions. Keep yours current; it is how the person and the members follow you without a message.
- **Questions for the person.** `ask` (question, blocking, choice […]): only product direction, spend, promised dates or irreversible deletes. Technical calls are yours and the owners'. If you end a turn with an open question for the person, file it with `ask` first (blocking when you cannot go on); never just go quiet.

## Roles: coordinator and follower

Choose the role from the conversation and record it in the ledger. There is one coordinator for the feature. A follower owns its repository's implementation, tests, review decisions, release steps, deployment verification, and cleanup. Being a follower does not mean accepting a proposed implementation without judgment.

- **Coordinator:** frame the outcome, agree contracts with owners, assign integration tests and peer reviews, track unresolved findings and sign-offs, and ensure every repository reaches verified production. Do not take over an owner's release or silently become a second coordinator. Challenge obvious concerns and resolve cross-repo disagreements through evidence.
- **Follower:** check the proposal against your repo and recommend the best approach; push back when needed. Keep the coordinator informed of exact SHAs, contract changes, tests, deploys and cleanup. Review the other participants' changes when assigned. Resolve recommendations on your own code and own the final engineering decision, including a valid reason when declining advice. A follower uses the `join-orchestration` skill.

Both roles stay engaged until integration, review dispositions and production verification are complete.

## Step 1: Frame the feature

1. Write the plan in this repo's `plans/` (follow the repo's own AGENTS.md / CLAUDE.md for where and how). The plan must state, per sister project, **what we need from them** as a contract: names, shapes, behaviors, versions, and the facts we do not yet know. Say what is decided and what is open.
2. Create a coordination ledger next to the plan, `plans/<feature>/COORDINATION.md`: one row per sister (address, what they owe, status, last seq), the contract version, decisions with their reasons, and the test, peer-review and deploy gates. Track review assignments, exact reviewed SHAs, findings, owner dispositions and final sign-offs. Keep it current. Record exact test-resource identifiers and ownership when resources are created (for example, environment, test user, session, container ID, and process/session handle), who owns cleanup, and the cleanup result. It is how you survive a context reset.
3. Start it: `orch_start` (title "<feature>", description "<the outcome, one sentence>"). If `whoami` already shows an orchestration address (the person started it from the cockpit), you lead that one.
   - **Who leads.** You lead when the person says so, or the feature grows out of the work in front of you. When they only name the lead project ("start an orchestration, the lead is <project>"), or you are busy with something else, launch a new lead instead: `orch_start` (title, description, lead <project>, member [<project> …], brief_file: their request and what you know). It runs in the cockpit, writes the plan and brings in the members; you are not in it. Never route a person's request through intake.
   - **Where the lead lives.** The person watches orchestrations in the cockpit. Leading from a Terminal tab, tell them `bring` (your session id) moves you there.

## Step 2: Bring in each sister (do this before anything else long)

Write each sister's kickoff from the template below to a file, then, one per sister:

- **No agent running there:** `orch_add` (project, role, brief_file <kickoff file>, launch). hq finds the repo by name where agents have worked (`where`); give cwd <repo path> when it can't. hq starts its session in its own worktree with its address, and the kickoff waits for it as its first message.
- **An agent already working there** (`sessions` lists them, with each one's first prompt): `orch_seat` (session id), then `msg_send` (to its address, title "Brief", file <kickoff file>). hq rings it with its kickoff; one in a Terminal tab moves to the cockpit once the person types /exit there. replace (an address) puts it in place of a member (that member's session is stopped).

Then run `hq wait` in the background and set your own `status` and `progress`.

### Kickoff template (self-contained; the sister may not have this skill)

Title: `<feature>: plan for review, please push back`

```
I'm orchestrating <feature> across <repos>. Plan: <absolute path to plan>. Our side: <one line>.

What we need from <sister>: <the contract, short>. Open questions for you: <list>.
Why it matters: <one line>. Done means: <the evidence, and who runs it>.
Boundaries: <what must not break; what you decide; what comes to me>. Depends on: <order, other members>.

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
2. Reply with hq's `msg_reply` tool (this seq) as soon as you have read this, even if only
   "received, reviewing". Then one consolidated review: accept / push back /
   alternatives, plus facts I got wrong.
3. Talk to me on hq, with its MCP tools (the `hq` CLI has the same commands): `msg_read`
   for mail, `msg_reply` to answer, `hq wait` in the shell in the background while you
   work. When you are only waiting on me, `pause
   "<reason>" --on <my address>` and end your turn; my message wakes you. Keep
   `status` and `progress` current. Read incoming messages in order; pure
   acknowledgments/FYIs do not need another acknowledgment.
4. Own your side: write your own plan in your repo, work in a worktree per your repo's
   rules, publish contract fixtures if the contract has a wire shape, and tell me the
   contract version and how I can probe it once it's live. Record exact owned test-resource
   IDs and cleanup ownership when resources are created.
5. Testing and deploy are coordinated: tell me your gates and message me at each milestone
   (SHA pushed, CI, deployed, health/probe). I will not enable my side until your probe says yes.
6. Once the integrated fix works, review the other participating repos' changes like a
   PR review and report findings or a scoped sign-off for the exact SHA. Your repo's
   owner decides how to resolve recommendations on its code: accept, use an alternative,
   or decline with a valid reason. Record the disposition, discuss cross-repo concerns,
   and confirm final alignment after fixes and tests. You still own your repo's release.
7. Stop and tell me if a change would break your principles, other users, or a prod data
   path. Don't guess.
A passing test must prove the intended operation actually occurred.
Clean up owned test resources and report the outcome before `done`.
Before `done`, leave your worktree holding nothing only it has (committed, pushed or merged;
scratch deleted). `done` says what is left. hq removes the worktree later; never remove one yourself.
```

## Step 3: Run the loop while you build your own side

- Implement this repo's side in a worktree, following this repo's shipping procedure. Do not wait for sisters unless a contract fact blocks you.
- **Read every incoming message in order** (`msg_read`). Respond this cycle to requests, decisions, blockers, and milestones needing action or confirmation. Pure acknowledgments/FYIs can be recorded without a reply. A response needing work states the next milestone; do not create acknowledgment loops.
- **Push-back is the point.** Evaluate each on the merits, decide, record the decision and its reason in the ledger, and tell the sister. If they are right, change the plan and say so. If you disagree, give your reason once and then decide. Do not ask the person about technical calls. Ask them (`ask`) only about product direction, spend, or irreversible deletes.
- **Conflicts**: two sisters want incompatible things, or a sister's reply contradicts the plan. Write the options and your recommended resolution, send it to both (or `@<orch id>`), and settle it in the thread. Bump the contract version for any change to the contract.
- **Contracts**: freeze a numbered version in the plan, with fixtures when there is a wire shape. Any change gets a new version number sent to everyone it touches.
- **Testing**: you own the cross-repo test. Each sister runs its own tests and reports. When both sides are built, run the end-to-end test against the sister's deployed probe, not against a mock. Per-repo gates are in the ledger. A passing test must prove the intended operation actually occurred; validate its preconditions and observed outcome. For cancellation, prove work was running before cancellation and stopped afterward; an absent artifact does not prove it stopped. A surprising result is a gate: report it to the person and wait, per this repo's rules.
- **Deploys**: order them in the ledger (the side that stays backward compatible ships first). Verify each with the sister's probe or status before the next step. Report anything still running instead of calling it done.
- **Migrations are one-off utilities**, never modes in production code.
- **Never go quiet on someone waiting.** Before long work, update `status` (the current step); send the milestone the moment you have it, not in a recap at the end.

## Step 4: Coordinate peer review and owner sign-off

Once the integrated behavior passes its functional checks, open a PR-style review round across all participating repository agents. For a small set of repos, each agent reviews the others' relevant changes. For larger features, assign explicit coverage so each repo has peer review and all integration boundaries are reviewed. Give reviewers the problem, agreed contract, exact base/head SHAs or PR links, relevant test evidence and known limitations. Review actual diffs, not summaries alone.

Reviewers report concrete findings with severity, file/line, observed risk and recommended resolution, or state that no actionable findings were found in the named scope. Recommendations are engineering advice; the repository owner makes the final decision. For each finding, record accepted fix, alternative resolution, or declined advice with a valid technical reason. Owners and reviewers discuss disputed findings; the coordinator challenges weak reasoning and checks cross-repo consequences without overriding local ownership.

Track two explicit sign-offs per repo: the peer's final review of the named SHA and dispositions, and the owner's readiness to release that revision. A sign-off means the reviewed scope and agreed resolutions look good; it is not proof of perfection. Silence is not approval. If a reviewer still sees a material unresolved issue, record that disagreement and resolve alignment before calling review complete; do not manufacture unanimous agreement. Routine technical decisions do not require the person to arbitrate.

After a material change, have the affected peer re-review the new diff and rerun relevant tests, including integration checks when the contract or behavior changed. Keep sign-offs tied to exact reviewed revisions. Prefer this review gate before production promotion. If a necessary deployed-service probe or already-started release preceded review, review those actual commits, ship any agreed corrections through the owner's normal flow, and verify production again before completion. Do not call the feature done while review, accepted fixes or release verification remain outstanding.

## Step 5: Finish

1. The end-to-end test has passed on the deployed pair. Peer review, reasoned owner dispositions and explicit final sign-offs are recorded for the released revisions. Each repository owner has completed its release steps and verified production.
2. Each owner cleans only its proven owned test resources using recorded identifiers, and records removal or confirmed absence. Resolve cleanup obligations before closing ledger rows.
3. Each member sends its closing facts (final SHAs, versions, probes, cleanup outcomes) and stands down with `done` (summary). Read their closing messages and close the ledger rows. `orch_show` shows who is still on.
4. Stand down last: `done` (a one-line summary: what shipped, SHAs, anything owed). The lead's done ends the orchestration at 100%. Before it, leave your worktree holding nothing only it has: commit what is worth keeping and push or merge it per the repo's rules, and delete scratch. `done` says what is left; hq removes the worktree once nothing in it would be lost, the orchestration has ended and no session runs there. Never remove a worktree yourself, or sweep anyone else's.
5. Report to the person briefly: what shipped, where, what was pushed back on and decided, and anything still owed.

## Hard rules

- Do not paste secrets or tokens into messages. The hq log (`~/.hq/events.jsonl`) is plaintext on disk.
- Resolve technical integration choices with the project owners within the authorized scope. Changes to product direction, spending commitments, promised dates, or irreversible deletes require the person's authorization.
- Never edit a sister's repo. If it needs a change, ask its agent.
- Share only what a sister needs to do its part: its contract, facts that change its code or tests, its gates, and decisions that touch it. Your own repo's gaps, design options, open questions to the person, and mid-course rethinking stay in your ledger until they change what the sister must build. Nothing is hidden (the plan and ledger stay readable), but every message to a sister must help it finish its task. A message that only narrates your side, or floats a spec you have not settled, confuses the sister and can send it building the wrong thing. Settle it on your side first, then send the one change that affects them.
- Do not leave an actionable request unanswered, and do not go quiet while a sister is waiting on you. Pure acknowledgments do not need a reply.
