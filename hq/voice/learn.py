"""Needle's learning loop: the person's own voice commands become training data, a platform round trains on them, a gate
decides, and a better model replaces the old one (voice/training/README.md).

1. Label. ~/.hq/voice.jsonl holds every command (words, screen, tools), the reasoner's answer when asked, and what
   happened next. Certain labels: "wrong" (said or clicked) and a dismissed "Did you mean" mean it was wrong; a pick,
   or a command that ran and was never marked wrong, means it was right. Everything else, and every wrong one, goes
   to a judge (the reasoner) with what the person did in the next minute; "unclear" stays out. Judgments are cached.
2. Build. The base data (rounds 1-3, with the learned tools added) plus the person's labelled commands x3. A fixed 20% of
   the person's own commands (by id) never train: they are the gate's test set.
3. Train on the Cactus platform (the only trainer that keeps Needle's confidence; one run of the plan per round).
   Only `run()` spends a run, and only the person starts it (cockpit button or `hq learn run`).
4. Gate. The new model must beat the current one on the person's test set (or, before there is one, on the base validation
   set), not lose more than a point on validation, and let no more confident wrong effects through.
5. Promote, keeping every version; `revert()` goes back one.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from .. import core
from ..core import HQError
from . import reasoner as reasoner_mod
from . import settings as settings_mod
from .cockpit import VOICE, WRONG, learned_tools

WEIGHT = 3                 # the person's own commands count three times next to the generated base data
DUE_MISSES, DUE_WEEKLY = 150, 50
LEARNED = {WRONG["name"], *VOICE}          # the functions round 3 never saw: `wrong` and hq/actions.py's voice ones
EFFECTS = {"answer", *VOICE}               # every voice function from the registry acts on agents or orchestrations
EFFECT_ACTIONS = {"submit the prompt", "wake", "lid mode off", "let the Mac sleep"}
DEPTH = 18
# The data the shared model (cockpit-v3) was trained on, in the repo's training kit (voice/training/data/). A source
# checkout has it beside the package; an installed hq downloads it once. Either way it lands in ~/.hq/voice/learn/base.
SEED = Path(__file__).resolve().parents[2] / "voice" / "training" / "data"
SEED_URL = "https://raw.githubusercontent.com/Mvp2o-ai/hq/main/voice/training/data"


def home() -> Path:
    d = core.home() / "voice" / "learn"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _jsonl(path: Path) -> list[dict]:
    try:
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    except (OSError, ValueError):
        return []


def _write(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def norm(calls) -> list:
    return [(c.get("name"), json.dumps(c.get("arguments") or {}, sort_keys=True)) for c in calls or []]


# ----- 1. Cases and labels --------------------------------------------------------------------------------------

def cases(records: list[dict] | None = None) -> dict[str, dict]:
    """Every voice command by id, with the reasoner's answer and what happened next."""
    out: dict[str, dict] = {}
    for r in _jsonl(core.home() / "voice.jsonl") if records is None else records:
        rid = r.get("id")
        if not rid:
            continue
        if "said" in r and "facts" in r:
            out[rid] = {"id": rid, "ts": r.get("ts"), "said": r["said"], "facts": r["facts"],
                        "tools": r.get("tools_learned") or r.get("tools") or [], "needle": r.get("calls") or [],
                        "confidence": r.get("confidence"), "fallback": None, "outcomes": []}
        elif rid in out and "fallback" in r:
            out[rid]["fallback"] = r["fallback"]
        elif rid in out and "outcome" in r:
            out[rid]["outcomes"].append(r["outcome"])
    return out


def final_calls(c: dict) -> list[dict]:
    """What voice offered or ran: the reasoner's answer when it had one, else Needle's."""
    fb = c.get("fallback")
    return fb["calls"] if fb and fb.get("commands") else c["needle"]


def certain(c: dict) -> tuple[str, list[dict] | None]:
    """("right", calls) or ("judge", None): the only rules here are what the person said or clicked."""
    what = {o.get("what") for o in c["outcomes"]}
    if "wrong" in what or "dismissed" in what:
        return "judge", None
    if "picked" in what or "ran" in what:
        return "right", final_calls(c)
    return "judge", None


JUDGE_SYSTEM = (
    "You review one voice command the person gave a terminal dashboard (the cockpit), to label it for training. You get "
    "what they said, the screen, the tools, what voice did, whether they marked it wrong (and what they meant, if they "
    "said), and the cockpit commands they ran by hand in the next minute. Decide what voice should have called. "
    "verdict: right (what voice did was right), wrong (give the calls it should have made with these tools, or [] "
    "if it should have done nothing), or unclear (you can't tell; it will be left out). Don't guess: a later "
    "command can be a new intention, not a correction.")
JUDGE_SCHEMA = {"type": "object", "properties": {
    "verdict": {"type": "string", "enum": ["right", "wrong", "unclear"]},
    "calls": reasoner_mod.SCHEMA["properties"]["calls"], "reasoning": {"type": "string"}},
    "required": ["verdict", "calls", "reasoning"]}


def judge(c: dict, r: reasoner_mod.Reasoner) -> dict:
    case = {"said": c["said"], "screen": c["facts"], "tools": c["tools"], "voice_did": final_calls(c),
            "marked_wrong": [o.get("meant") or True for o in c["outcomes"] if o.get("what") in ("wrong", "dismissed")],
            "then_ran_by_hand": [o.get("command") for o in c["outcomes"] if o.get("what") == "followed"]}
    got = r.complete(JUDGE_SYSTEM, json.dumps(case), JUDGE_SCHEMA)
    verdict = got.get("verdict") if got.get("verdict") in ("right", "wrong", "unclear") else "unclear"
    calls = final_calls(c) if verdict == "right" else (got.get("calls") or [])
    return {"id": c["id"], "verdict": verdict, "calls": calls, "reasoning": str(got.get("reasoning") or "")[:300],
            "by": r.name}


def labels(with_judge: bool = True) -> list[dict]:
    """[{id, calls, source, reasoning, test}] for every command with a usable label; judgments are cached."""
    cache_path = home() / "judged.jsonl"
    cache = {j["id"]: j for j in _jsonl(cache_path)}
    r = reasoner_mod.get(settings_mod.load().get("fallback", "claude")) if with_judge else None
    out = []
    for c in cases().values():
        kind, calls = certain(c)
        if kind == "right":
            out.append({"id": c["id"], "calls": calls, "source": "own", "case": c})
            continue
        if not c["outcomes"] or r is None:
            continue                                   # nothing happened after it, nothing to learn from
        if c["id"] not in cache:
            try:
                cache[c["id"]] = judge(c, r)
            except HQError:
                continue
            with open(cache_path, "a") as f:
                f.write(json.dumps(cache[c["id"]]) + "\n")
        j = cache[c["id"]]
        if j["verdict"] != "unclear":
            out.append({"id": c["id"], "calls": j["calls"], "source": "judge", "reasoning": j["reasoning"], "case": c})
    for lab in out:
        lab["test"] = int(hashlib.sha1(lab["id"].encode()).hexdigest(), 16) % 5 == 0
        lab["miss"] = norm(lab["case"]["needle"]) != norm(lab["calls"])
    return out


def example(lab: dict) -> dict:
    c = lab["case"]
    return {"system": c["facts"], "query": c["said"], "tools": c["tools"], "answers": lab["calls"],
            "reasoning": lab.get("reasoning") or f"{c['said']!r} -> " + (
                "; ".join(f"{x['name']} {json.dumps(x.get('arguments') or {})}" for x in lab["calls"]) or "nothing")}


# ----- 2. Build ------------------------------------------------------------------------------------------------

def augment(row: dict) -> dict:
    """A base row with the learned tools added, built from its own screen facts, so every row offers the same set."""
    names = {t["name"] for t in row["tools"]}
    if "wrong" in names:
        return row
    titles = re.findall(r"orchestration ([^;]+?): (?:not )?on screen", row["system"])
    m = re.search(r"sessions: ([^;]+)", row["system"])
    sessions = [re.sub(r" \([a-z]+\)$", "", s.strip()) for s in m.group(1).split(", ")] if m else []
    agents = list(dict.fromkeys(re.sub(r" \([a-z]+\)$", "", a.strip()) for listed in re.findall(r"agents: ([^;]+)", row["system"])
                                for a in listed.split(", ")))
    return {**row, "tools": row["tools"] + learned_tools(titles, sessions, agents)}


def seed(name: str) -> bytes:
    """cockpit-v3's `name` file (train, validation, test), gzipped: from the checkout, else from the repo online."""
    local = SEED / f"{name}.jsonl.gz"
    if local.exists():
        return local.read_bytes()
    url = f"{SEED_URL}/{name}.jsonl.gz"
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            return r.read()
    except OSError as exc:
        raise HQError(f"could not download the base training data from {url}: {exc}") from exc


def base(name: str) -> list[dict]:
    path = home() / "base" / f"{name}.jsonl"
    if not path.exists():
        try:
            rows = gzip.decompress(seed(name))
        except OSError as exc:
            raise HQError(f"the base training data for {name} is not gzip: {exc}") from exc
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(rows)
    return [augment(r) for r in _jsonl(path)]


def build(round_dir: Path, labs: list[dict]) -> dict:
    own_train = [example(x) for x in labs if not x["test"]]
    own_test = [example(x) for x in labs if x["test"]]
    train = base("train") + own_train * WEIGHT
    _write(round_dir / "train.jsonl", train)
    _write(round_dir / "validation.jsonl", base("validation"))
    _write(round_dir / "test.jsonl", base("test") + own_test)
    _write(round_dir / "own_test.jsonl", own_test)
    return {"train": len(train), "own_train": len(own_train), "own_test": len(own_test)}


# ----- 3-5. Train, gate, promote -------------------------------------------------------------------------------

def versions() -> list[dict]:
    return _jsonl(home() / "versions.jsonl")


def current() -> dict:
    s = settings_mod.load()
    return {"model": str(settings_mod.model_path(s)), "tools": s.get("model_tools", "five")}


def five(row: dict) -> dict:
    """A row as a model trained on the five tools gets it: the learned tools left out."""
    return {**row, "tools": [t for t in row["tools"] if t["name"] not in LEARNED]}


def score(weights: str, rows: list[dict], tools: str) -> dict:
    """Needle alone on these rows: right count, and confident wrong effects (would have acted on a mistake)."""
    import cactus
    right = risky = 0
    conf: list[tuple[bool, float]] = []
    for row in rows:
        row = row if tools == "learned" else five(row)
        a = cactus.Cactus(tools=row["tools"], system=row["system"], weights=weights, stateless=True)
        try:
            got = a.complete(row["query"])
        finally:
            a.close()
        ok = norm(got.get("function_calls")) == norm(row["answers"])
        right += ok
        c = got.get("confidence")
        if c is not None:
            conf.append((ok, c))
        effect = any(x.get("name") in EFFECTS or (x.get("arguments") or {}).get("action") in EFFECT_ACTIONS
                     for x in got.get("function_calls") or [])
        risky += (not ok) and effect and c is not None and c >= 0.9
    r_, w_ = [c for ok, c in conf if ok], [c for ok, c in conf if not ok]
    auc = (sum((a > b) + 0.5 * (a == b) for a in r_ for b in w_) / (len(r_) * len(w_))) if r_ and w_ else None
    return {"right": right, "of": len(rows), "risky": risky, "auc": auc}


def gate(new: str, round_dir: Path) -> dict:
    cur = current()
    own = _jsonl(round_dir / "own_test.jsonl")
    val = _jsonl(round_dir / "validation.jsonl")
    out = {"new": {"val": score(new, val, "learned")}, "old": {"val": score(cur["model"], val, cur["tools"])}}
    if own:
        out["new"]["own"], out["old"]["own"] = score(new, own, "learned"), score(cur["model"], own, cur["tools"])
        primary = out["new"]["own"]["right"] > out["old"]["own"]["right"]
        held = out["new"]["val"]["right"] >= out["old"]["val"]["right"] - max(1, len(val) // 100)
    else:
        primary = out["new"]["val"]["right"] > out["old"]["val"]["right"]
        held = True
    safe = sum(p["risky"] for p in out["new"].values()) <= sum(p["risky"] for p in out["old"].values())
    out["pass"] = primary and held and safe
    out["why"] = ("better on " + ("the person's own commands" if own else "validation") if out["pass"] else
                  "not better on " + ("the person's own commands" if own else "validation") if not primary else
                  "worse on validation" if not held else "more confident wrong effects")
    return out


def promote(cact: Path, n: int, gate_result: dict, job: str | None) -> Path:
    dest = core.home() / "voice" / "models" / f"cockpit-r{n}-{DEPTH}L.cact"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(cact, dest)
    prev = current()
    s = settings_mod.load()
    s["model"], s["model_tools"] = str(dest), "learned"
    settings_mod.save(s)
    with open(home() / "versions.jsonl", "a") as f:
        f.write(json.dumps({"ts": core.iso(core.now()), "round": n, "model": str(dest), "tools": "learned",
                            "previous": prev, "gate": gate_result, "job": job}) + "\n")
    return dest


def revert() -> dict:
    """Go back to the model before the current one."""
    cur = current()["model"]
    v = next((x for x in reversed(versions()) if x.get("model") == cur and x.get("previous")), None)
    if v is None:
        raise HQError("the current model is the first one; nothing to revert to.")
    s = settings_mod.load()
    s["model"], s["model_tools"] = v["previous"]["model"], v["previous"]["tools"]
    settings_mod.save(s)
    with open(home() / "versions.jsonl", "a") as f:
        f.write(json.dumps({"ts": core.iso(core.now()), "revert": cur, "model": v["previous"]["model"],
                            "tools": v["previous"]["tools"]}) + "\n")
    return v["previous"]


def _state(**k) -> None:
    (home() / "state.json").write_text(json.dumps({"ts": core.iso(core.now()), **k}))


def state() -> dict:
    try:
        return json.loads((home() / "state.json").read_text())
    except (OSError, ValueError):
        return {"phase": "idle"}


def platform_key() -> str:
    """The Cactus key a round trains with: the voice settings' (hq voice setup --cactus-key), else CACTUS_API_KEY."""
    key = settings_mod.load()["cactus"]["key"] or os.environ.get("CACTUS_API_KEY", "")
    if not key:
        raise HQError("no Cactus key: add one in Voice settings (Learning) or with `hq voice setup --cactus-key`.")
    return key


def run() -> dict:
    """One round: label, build, train on the platform (spends one run), gate, promote or keep. The person starts it."""
    key = platform_key()
    rounds = [v["round"] for v in versions() if "round" in v]
    n = max(rounds, default=3) + 1
    round_dir = home() / "rounds" / f"r{n}"
    try:
        _state(phase="labelling", round=n)
        labs = labels()
        sizes = build(round_dir, labs)
        _state(phase="training", round=n, **sizes)
        out = round_dir / "models"
        p = subprocess.run([sys.executable, "-m", "cactus", "platform", "finetune", str(round_dir / "train.jsonl"),
                            str(round_dir / "validation.jsonl"), str(round_dir / "test.jsonl"),
                            "--suffix", f"cockpit-r{n}", "--depth", str(DEPTH), "--out", str(out)],
                           capture_output=True, text=True, env={**os.environ, "CACTUS_API_KEY": key})
        (round_dir / "platform.log").write_text(p.stdout + p.stderr)
        made = sorted(out.glob("*.cact")) if out.exists() else []
        if p.returncode != 0 or not made:
            raise HQError(f"the platform run failed: {(p.stderr or p.stdout).strip()[-300:]}")
        _state(phase="gating", round=n, **sizes)
        g = gate(str(made[0]), round_dir)
        job = next(iter(re.findall(r"ftjob-[0-9a-f-]+", p.stdout)), None)
        (round_dir / "gate.json").write_text(json.dumps(g, indent=1))
        if g["pass"]:
            dest = promote(made[0], n, g, job)
            _state(phase="done", round=n, promoted=True, model=str(dest), why=g["why"], gate=g)
        else:
            _state(phase="done", round=n, promoted=False, why=g["why"], gate=g)
        return state()
    except Exception as exc:
        _state(phase="failed", round=n, error=str(exc)[:500])
        raise


def status() -> dict:
    """What the cockpit shows: labelled commands, misses since the last round, whether a round is due, the week."""
    labs = labels(with_judge=False)
    last = max((v["ts"] for v in versions() if "round" in v), default=None)
    since = [x for x in labs if x["miss"] and (last is None or (x["case"]["ts"] or "") > last)]
    week_ago = core.iso(core.now() - 7 * 86400)
    week = [c for c in cases().values() if (c["ts"] or "") >= week_ago]
    alone = sum(1 for c in week if not c["fallback"])
    st = state()
    return {"labelled": len(labs), "misses_since": len(since),
            "due": len(since) >= DUE_MISSES or (len(since) >= DUE_WEEKLY and (last is None or last < week_ago)),
            "week": {"commands": len(week), "needle_alone": alone, "asked_reasoner": len(week) - alone,
                     "wrong": sum(1 for c in week if any(o.get("what") == "wrong" for o in c["outcomes"]))},
            "model": current(), "versions": len([v for v in versions() if "round" in v]), "round": st}


def start() -> None:
    """Run a round in the background (the cockpit's button); its progress is in state.json."""
    if state().get("phase") in ("labelling", "training", "gating"):
        raise HQError("a round is already running.")
    platform_key()                          # no key: say so now, not after labelling
    _state(phase="starting")
    log = open(home() / "run.log", "a")
    subprocess.Popen([sys.executable, "-m", "hq", "learn", "run"], stdout=log, stderr=log, start_new_session=True)
    time.sleep(0.1)
