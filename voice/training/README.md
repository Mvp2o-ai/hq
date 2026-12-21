# Train your own cockpit model

The cockpit's voice commands ("hey cockpit, go to the api agent") are turned into actions on your Mac by a small
tool-calling model: [Needle](https://huggingface.co/Cactus-Compute/needle3) (`needle-3`, Apache-2.0, by Cactus
Compute), fine-tuned for the cockpit. `hq voice setup` downloads the shared one, `cockpit-v3-18L.cact`. This folder
is how that model was made, so you can make one of your own: for your own phrasing, more commands, or other names.

## What the model does

One spoken command in, a list of tool calls out (or none, when nothing fits). It gets two things with each command,
both built by `Screen` in [hq/voice/cockpit.py](../../hq/voice/cockpit.py) from what is on the screen right now:

- **Tools.** Five of them: `go_to` (an orchestration, a session, the wall, the next thing that needs you, or an agent's
  window by name or color), `window` (maximize, restore, clear or submit the prompt), `scroll`, `control` (mic off,
  lid mode off, let the Mac sleep, wake an orchestration), and `answer` when an agent has asked you a question. Names
  on screen are each argument's `enum`, so the model picks names and never writes them.
- **Screen facts**, as one line in `system`: which view is open, the focused window, each orchestration with its
  agents and window colors, the loose sessions, and the open question.

The cockpit maps the calls to its own commands with a fixed table (`Screen.commands()`); it never reads the words.

So the training data is just that: rows of `{system, query, tools, answers}`, one cockpit and one command each.
Every row here is built with the same `Screen`, so the data always matches what the model sees at run time.

## What is here

| | |
|---|---|
| `cockpits.py` | made-up cockpits seen through `Screen`; checks; the fresh test cockpit (names in no training data) |
| `generate.py` | writes examples: random cockpits, and Claude Haiku saying what a person would say and what it means |
| `build.py` | the three platform files, each example with a short reasoning line |
| `evaluate.py` | scores a model on your Mac, by kind of command, with how well its confidence works |
| `data/` | the data cockpit-v3 was trained on (3,055 train, 340 validation, gzipped), the 20 fresh test cases, and the name pools and look-alike title families the generator draws from |

Work in this folder of a clone of the repo (`cd voice/training`), with Python 3.11+. Everything you make goes to
`out/` and `models/` here (ignored by git). `generate.py` and `build.py` need nothing else; `evaluate.py` and the
platform commands need the `cactus` package, which hq's voice install has
(`$(dirname "$(readlink -f "$(which hq)")")/python` is that Python), or `pip install cactus-compute`.

## 1. Generate examples

The writer is Claude Haiku through `claude -p` on your Claude Code login (no tools, no MCP, no session saved), so it
counts against that plan's usage. Each cockpit gives 16 to 20 examples; any example that names a tool or value not on
its screen is dropped.

```sh
python generate.py data basic 75            # every kind of command      -> out/basic.jsonl
python generate.py data lookalike 75        # titles that share words    -> out/lookalike.jsonl
python generate.py data family 26           # dropped first words        -> out/family.jsonl
```

The three mixes are the three rounds that made cockpit-v3. Round 1 alone (basic) confused titles that share words;
round 2 (lookalike) fixed spoken numbers, two-action sentences and refusals; round 3 (family) fixed titles said
without their first word ("search filters" for "New search filters"). Add more with a new seed range (`--start 1000`).

To change what is said, edit the mix prompts in `generate.py`. To use other names, make new pools
(`generate.py pools`, `generate.py families`; they go to `out/` and are used from there). To add a command, add its
tool in `hq/voice/cockpit.py` (and its row in `Screen.commands()`), then generate: the examples pick it up.

Read a sample of what came out before you train on it. The writer is good, not perfect.

## 2. Build the platform files

```sh
python build.py --base       # cockpit-v3's data plus everything in out/*.jsonl
python build.py              # only your examples
```

This writes `out/platform/train.jsonl`, `validation.jsonl` and `test.jsonl`. 10% of your new examples (at least 100
when there are enough) validate. The test file is the fresh cockpit's 20 cases. Cactus asks for at least 1,000
training examples and 100 each for validation and test; fewer still run, but the scores get noisy, so add test cases
of your own on a cockpit whose names are in no training data if you want a firmer number.

`build.py --base` with nothing in `out/` rebuilds cockpit-v3's own files.

## 3. Train on the Cactus platform

Training runs on Cactus's servers, not your Mac. It needs a [Cactus account](https://cactuscompute.com) with a paid
plan, and **each run costs money** (one run of the plan per fine-tune; see their pricing page before you start). As of
December 2026 a one-time Starter plan included 3 fine-tune runs; cockpit-v3's run took about 1 h 25 min.

Only the platform trains Needle's confidence score, which the cockpit uses to decide when to act, when to ask
Haiku, and when to ask you. A model fine-tuned locally with `cactus finetune` reports no confidence.

Make an API key in the Cactus console and put it in `CACTUS_API_KEY` (never in a file in this repo). Then:

```sh
python -m cactus platform billing           # what your plan has left
python -m cactus platform finetune out/platform/train.jsonl out/platform/validation.jsonl \
    out/platform/test.jsonl --suffix my-cockpit --max-depth 20 --out models/
```

It uploads the three files, trains every size from 2 up to 20 layers, scores each on validation and test, and
downloads the models to `models/`. Pick a size by those scores and by speed: cockpit-v3 is 18 layers (31 ms a
command on an M3 Mac); smaller sizes are faster and usually score lower. `--depth 18` downloads only that size.

## 4. Evaluate

On your Mac, free:

```sh
python evaluate.py models/<your model>.cact out/platform/validation.jsonl
python evaluate.py ~/.hq/voice/models/cockpit-v3-18L.cact out/platform/validation.jsonl   # the shared one
```

It prints the score per kind of command (go to a place, an agent, a color, two actions, do nothing...), the fresh
cockpit's misses, and how well confidence separates right answers from wrong ones at each threshold. For
reference, cockpit-v3 scores 14/20 on the fresh cockpit and about 94% on its validation set. Keep the old model unless the
new one holds every kind of command.

## 5. Use it

Point the cockpit at it in `~/.hq/voice.json`:

```json
{"model": "/path/to/my-cockpit-18L.cact"}
```

and restart the cockpit: `hq service restart desk`. If it acts too often or asks too often, the thresholds
(`threshold` for moving around, `threshold_effects` for commands with effects) are in the cockpit's Voice settings.

## Learning from your own commands: `hq learn`

hq's voice is a self-improvement loop: what you say and what you do next become the next model's training
data. Recording is always on; retraining runs only when you start it. Every command is logged to
`~/.hq/voice.jsonl` with what happened next: a "Did you mean" you picked or dismissed, "hey cockpit, that was
wrong", or what you did by hand right after. `hq learn` turns those into labels (Haiku judges the unclear ones),
adds them three times over to cockpit-v3's base data, trains on the Cactus platform, and replaces your model only
if the new one is better on a held-out fifth of your own commands and no worse on validation.

```sh
hq learn status      # labelled commands, misses since the last round, whether a round is due
hq learn run         # one round: label, build, train (spends one platform run), gate, promote or keep
hq learn versions    # every round and why it was kept or not
hq learn revert      # back to the previous model
```

It needs: hq with voice (`install.sh --voice`), the `claude` CLI for the judge,
`CACTUS_API_KEY` set for the process that runs the round, and a plan with a run left. A round never starts on its
own: you start it here or with **Train a round now** in the Voice settings. The base data comes from `data/` in a
clone, or is downloaded from this repo the first time, into `~/.hq/voice/learn/base/`.
