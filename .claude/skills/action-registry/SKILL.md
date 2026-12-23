---
name: action-registry
description: Add or change something the person or an agent can do in hq (a verb such as stop, remove, wake, message) so it reaches every surface from one definition - the CLI, the MCP tools, the cockpit, and voice (the reasoner and Needle). Use when adding a new function, command, button or voice command to hq, when one surface has a verb another lacks ("the agent can't do X", "there's no button for X", "voice can't X"), or when changing a verb's arguments.
---

# Action registry

hq has one source per verb, and every surface reads it. A new verb is written once there and the
surfaces follow. Wiring a verb by hand on one surface is drift: `hq orch stop` once existed twice, and
voice had no stop at all (plans/ACTIONS.md).

## The chain

| Layer | File | What you write |
|---|---|---|
| Event | `hq/orch.py` `fold` (or the module that owns the state) | a new event kind, only if no existing one records the change; add it to the gauge's recompute list if it changes membership or progress |
| Verb | `hq/verbs.py` (or `human.py`, `seat.py`) | the one core function. It checks who may act (`by` is the agent's address, or `addr.HUMAN` from the cockpit) and appends the event. Reuse the shared checks (`_member`, `_halt`) |
| CLI | `hq/cli.py` | a subcommand that calls the verb. Its arguments and `help` are the source of truth for every other surface |
| MCP | `hq/mcp.py` | nothing: tools are generated from the CLI parser (`orch remove` becomes `orch_remove`). Leave the verb out only through `EXCLUDED`, or by giving it no CLI twin (the person's alone, for example `leads.message`) |
| Registry | `hq/actions.py` `ACTIONS` | an `Action`: name (`member.remove`), title, a `run` that calls the verb as `addr.HUMAN`, `cli=` its twin, `Arg`s with a `kind` for each argument that names a thing, `ask_first=True` for anything that stops, removes or sends |
| Voice | the same `Action`, `voice=Voice(name, description)` | nothing else. `hq/voice/cockpit.py` makes it a reasoner function and adds it to Needle's learned set and to `learn.EFFECTS` |
| Cockpit | `hq/desk/static/app.js` | a `COMMANDS` entry, `server("member.remove", {after…})`, so the page runs it and lists it; a button with `data-cmd` where the person expects it |
| Timeline | `hq/desk/server.py` `TIMELINE_KINDS` and its label, `hq/bus.py` `fmt_line` | a row for a new event kind |
| Docs | `plugins/hq/skills/hq/SKILL.md` (the table), `plugins/hq/skills/orchestrate/SKILL.md` | one line so agents know the tool exists |

## Tests, one per surface

- CLI behaviour in `tests/test_hq.py`: what it changes, who may do it, what it refuses. Assert that the MCP tool
  exists (`mcp.tools(cli.build_parser())`).
- The cockpit in `tests/test_desk.py`: `self.act("<action>", {...})`, then `/api/state`.
- Voice in `tests/test_voice.py`: the reasoner's function maps back to the action with the on-screen names, and
  an `ask_first` action is offered, not run.
- `tests/test_actions.py` drift tests already fail if a twin names a missing CLI argument or the page lacks the
  action. Add the action to the `ALWAYS_ASK` check if it asks first.

Run them with `uv run python -m unittest discover -s tests`: plain `python3` skips the cockpit and voice
tests, which is about 54 of them.

## Needle

A new `Voice` function goes to the reasoner at once. Needle has not been trained on it: it may call it from the
description alone (it is a function-calling model), and whether it does is measured with
`voice/training/evaluate.py`, never assumed. The person's own commands train it in the next learning round, which
spends a Cactus platform run, so ask before you start one. Don't change a trained function's `Voice` description
casually: a training round learned that wording.

## Ship

The person's cockpit runs this checkout: restart it after the change. Then release (push, tag, gh release).
