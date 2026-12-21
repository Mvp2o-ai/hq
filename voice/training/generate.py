"""Training examples for the cockpit model: random cockpits, and a writer model that says what a person would say to
each one and which calls that means.

    python voice/training/generate.py pools                      name pools -> out/pools.json
    python voice/training/generate.py families                   look-alike title families -> out/families.json
    python voice/training/generate.py data MIX N [--start S] [--workers 8] [--model haiku]
        N cockpits of one mix, about 16-20 examples each -> out/MIX.jsonl (appends)

Mixes, in the order they were added to the shared model:
    basic      every kind of command on a random cockpit
    lookalike  titles that share words, one color per window, spoken numbers, two actions, things to refuse
    family     a family of look-alike titles where people drop a title's first word ("search filters" for
               "New search filters") and the answer must still be the exact full title

The writer is `claude -p` (Haiku by default) on your Claude Code login, so it counts against that plan's usage.
Every example is checked against its own tools; bad ones are dropped and counted. Pools and families are read from
out/ when you made your own, else from data/. Names of the fresh test cockpit (cockpits.FRESH) are kept out.
"""
from __future__ import annotations

import argparse
import json
import random
import re
import subprocess
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cockpits

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
ROLES = ["editor", "site", "api", "web", "worker", "docs", "tests", "app", "server", "ios"]
ASKS = [("Ship the build to {x} now?", ["yes", "no"]), ("Merge the {x} branch into main?", ["yes", "no"]),
        ("Which plan should I follow for {x}?", ["the first", "the second"]),
        ("Deploy {x} to production or staging?", ["production", "staging"]),
        ("Is it OK to delete the old {x} table?", ["yes", "no"])]
STOP = {"the", "a", "an", "and", "of", "for", "to", "in", "on", "with", "v2"}
words = lambda s: re.findall(r"[a-z0-9]+", s.lower())  # noqa: E731

NAMER = "You write realistic names for a software developer's multi-agent coding dashboard."

SYSTEM = """You write training examples for a tiny on-device tool-calling model (Needle) that turns one spoken voice
command for a coding dashboard (the "cockpit") into tool calls. You get the screen state (as the model sees it) and the
exact tools. Each example is: query (what the user said) and answers (the calls, in the order asked).

Rules for answers:
- Use only the tools and enum values given. Pick the option the user means even when they say only part of its name,
  say it loosely, or the speech recognizer garbled it ("search filters" means "New search filters"; "pay mints" means
  "Payments"; "atlas two" means "Atlas 2").
- A color ("the green one", "the teal window") means go_to with color. A name means go_to with agent or place.
- When a name exactly matches one option and loosely matches another, the exact one wins.
- Numbers said as words or digits go into count ("two pages" -> count 2). Omit amount/count when not said.
- Two actions in one sentence are two calls, in the order said ("open X and maximize it" -> go_to then window).
- Agent in another orchestration: go_to with both place and agent. Agent with no orchestration said: agent only.
- "home", "everything", "the dashboard", "back" mean go_to place "the wall".
- answers is [] when nothing fits: off-topic speech, a target that is not on screen or not in the options, or an action
  the tools don't offer (delete, close out, start a new orchestration, rename, open lid mode ON, turn the mic ON).
- Leave out arguments the user did not give.
Rules for queries: lowercase speech, no punctuation, as people actually talk to a screen: terse ("teal"), polite
("could you open the payments one"), filler ("uh go to the uh search thing"), garbled names; never mention tools."""

MIXES = {
    "basic": """Write {n} examples for this cockpit. Cover, roughly: 5 going to orchestrations/sessions/wall/needs by
partial or loose names; 4 going to agents by name or color (some with the orchestration named); 2 two-action sentences;
3 window actions (maximize, restore, clear the prompt, submit) in varied words; 2 scrolls with spoken numbers or
top/bottom; 1 control (mic off, lid mode off, let the Mac sleep, or wake an orchestration by partial name);
{ask}2 that must return []. Vary the phrasing; don't repeat the user's exact words across examples.""",

    "lookalike": """Write {n} examples for this cockpit. Several orchestration titles here share words, so the user's
words must pick the right one by the words that differ. Cover, roughly:
6 going to an orchestration (or waking one) by a partial name that fits exactly one of the similar titles;
3 going to agents by name or color (some naming the orchestration too);
3 two-action sentences (go somewhere then maximize, restore, clear, submit or scroll);
2 scrolls with spoken numbers ("scroll down four pages", "up 3 lines", "a couple of pages" means 2);
1 window action; 1 control (mic off, lid mode off, let the Mac sleep);
4 that must return []: delete / close out / rename / start a new orchestration, turn the mic ON, lid mode ON,
  a name that is not on screen, or chatter that is not a command ("hmm let me think", "that looks good").
{ask}Vary the phrasing; don't repeat the user's exact words across examples.""",

    "family": """Write {n} examples for this cockpit. The orchestrations {fam} share words; people say them partly,
often leaving out a title's first word, and the answer must still be that title's exact full name, picked by the words
that differ. Cover, roughly:
6 going to or waking one of {fam} by a partial name; include leaving out the first word (for "New search filters"
  they say "search filters") and saying only the words another title lacks;
2 the same for an agent in one of {fam} (go_to with place and agent);
2 two-action sentences (go to one of {fam}, then maximize, restore, clear, submit or scroll);
2 saying another title of the family exactly or nearly exactly, which must pick that title, not its look-alike;
2 going somewhere else on the screen (another orchestration, a session, a color, the wall);
2 that must return []: a name that fits none of the titles, or an action the tools don't offer (delete, rename,
  close out) on one of {fam}.
Vary the phrasing; don't repeat the user's exact words across examples.""",
}
SIZE = {"basic": 20, "lookalike": 20, "family": 16}
EXAMPLES = {"type": "object", "properties": {"examples": {"type": "array", "items": {"type": "object", "properties": {
    "query": {"type": "string"},
    "answers": {"type": "array", "items": {"type": "object", "properties": {
        "name": {"type": "string"}, "arguments": {"type": "object"}}, "required": ["name", "arguments"]}}},
    "required": ["query", "answers"]}}}, "required": ["examples"]}


def write(system: str, prompt: str, schema: dict, model: str) -> dict:
    """One structured answer from `claude -p`: no tools, no MCP, no settings, no session saved."""
    p = subprocess.run(["claude", "-p", "--model", model, "--no-session-persistence", "--tools", "",
                        "--strict-mcp-config", "--setting-sources", "", "--system-prompt", system,
                        "--json-schema", json.dumps(schema), "--output-format", "json", prompt],
                       capture_output=True, text=True, timeout=300)
    out = json.loads(p.stdout or "{}").get("structured_output")
    if out is None:
        raise RuntimeError(f"no structured output: {(p.stderr or p.stdout)[:300]}")
    return out


def load(name: str):
    path = OUT / name if (OUT / name).exists() else HERE / "data" / name
    return json.loads(path.read_text())


def save(name: str, data) -> None:
    OUT.mkdir(exist_ok=True)
    (OUT / name).write_text(json.dumps(data, indent=1) + "\n")
    print(f"wrote {OUT / name}")


# ----- Names --------------------------------------------------------------------------------------------------

def pools(model: str) -> None:
    lists = ("orchestrations", "sessions", "projects")
    schema = {"type": "object", "properties": {k: {"type": "array", "items": {"type": "string"}} for k in lists},
              "required": list(lists)}
    out = write(NAMER, "Write three lists. orchestrations: 220 titles of multi-repo software features or fixes being "
                "built by agents, 2 to 5 words each, in title or sentence case, varied domains (billing, auth, UI, "
                "infra, data, mobile, media, search, docs, AI), some sharing words with others (e.g. 'Search ranking' "
                "and 'Search filters'). sessions: 150 short names of one-off coding chats, 2 to 4 words, lower or "
                "sentence case. projects: 70 names of code repos or products as a developer would say them (e.g. "
                "'Payments', 'Docs Site', 'Android', 'Billing API', 'Atlas', 'web app'), some multiword, a few with "
                "numbers.", schema, model)
    save("pools.json", {k: sorted({s.strip() for s in out[k] if s.strip() and not set(words(s)) & cockpits.FRESH_NAMES
                                   and s.strip().lower() not in cockpits.FRESH_NAMES}) for k in lists})


def families(model: str) -> None:
    schema = {"type": "object", "properties": {"families": {"type": "array", "items": {
        "type": "array", "items": {"type": "string"}}}}, "required": ["families"]}
    out = write(NAMER, "Write 90 families of orchestration titles (multi-repo software features being built by "
                "agents). Each family is 3 titles, 2 to 4 words each, that a person could confuse because they share "
                "words, like 'Add New tab' / 'New search filters' / 'Tab ordering', or 'Fix login redirect' / 'Login "
                "page copy' / 'New redirect rules': at least one title starts with a word (New, Add, Fix, Update, "
                "Improve, Refactor, Migrate, V2...) that people leave out when saying it, and the rest of its words "
                "appear in another title of the family. Varied domains: payments, auth, search, infra, data, mobile, "
                "media, docs, AI, UI.", schema, model)
    save("families.json", [f for f in out["families"] if len(f) >= 2 and len(set(f)) == len(f)
                           and not any(t.lower() in cockpits.FRESH_NAMES for t in f)])


# ----- Cockpits -----------------------------------------------------------------------------------------------

def basic(P: dict, rng: random.Random) -> dict:
    titles = rng.sample(P["orchestrations"], rng.randint(2, 5))
    projects = rng.sample(P["projects"], 8)
    orchs = []
    for t in titles:
        agents = []
        for p in rng.sample(projects, rng.randint(1, 4)):
            if rng.random() < 0.15:          # two agents from one project: "<project> <role>"
                agents += [{"project": p, "role": r} for r in rng.sample(ROLES, 2)]
            else:
                agents.append({"project": p})
        orchs.append({"title": t, "agents": agents})
    st = {"orchestrations": orchs, "colors": {p: rng.choice(cockpits.COLORS) for p in projects},
          "sessions": [{"name": s, "color": rng.choice(cockpits.COLORS)}
                       for s in rng.sample(P["sessions"], rng.randint(0, 5))],
          "asks": [], "orch": None, "focus": None}
    if rng.random() < 0.65:
        st["orch"] = rng.randrange(len(orchs))
        st["focus"] = rng.randrange(len(orchs[st["orch"]]["agents"]))
    if rng.random() < 0.5:
        q, choices = rng.choice(ASKS)
        i = rng.randrange(len(orchs))
        st["asks"].append({"orch": i, "agent": rng.randrange(len(orchs[i]["agents"])),
                           "question": q.format(x=rng.choice(projects)), "choices": choices})
    return st


def lookalike(P: dict, rng: random.Random) -> dict:
    st = basic(P, rng)
    by = defaultdict(set)
    for t in P["orchestrations"]:
        for w in set(words(t)) - STOP:
            by[w].add(t)
    groups = [sorted(g) for g in by.values() if len(g) >= 2]
    if rng.random() < 0.7:                   # 2-3 titles that share a word
        g = rng.choice(groups)
        for o, t in zip(st["orchestrations"], rng.sample(g, min(len(g), rng.randint(2, 3)))):
            o["title"] = t
        if len({o["title"] for o in st["orchestrations"]}) != len(st["orchestrations"]):
            return lookalike(P, rng)
    colors = cockpits.COLORS[:]              # one color per window a color can mean
    rng.shuffle(colors)
    if st["orch"] is not None:
        for p in dict.fromkeys(a["project"] for a in st["orchestrations"][st["orch"]]["agents"]):
            st["colors"][p] = colors.pop() if colors else "grey"
    else:
        for s in st["sessions"]:
            s["color"] = colors.pop() if colors else "grey"
    return st


def family(P: dict, rng: random.Random, fams: list[list[str]]) -> tuple[dict, list[str]]:
    st = basic(P, rng)
    fam = rng.sample(rng.choice(fams), rng.randint(2, 3))
    others = [t for t in rng.sample(P["orchestrations"], 4) if t not in fam][:rng.randint(0, 2)]
    titles = fam + others
    rng.shuffle(titles)
    orchs = st["orchestrations"]
    while len(orchs) < len(titles):          # borrow agent lists when the family needs more orchestrations
        orchs.append({"title": "", "agents": [dict(a) for a in rng.choice(orchs)["agents"]]})
    st["orchestrations"] = orchs[:len(titles)]
    for o, t in zip(st["orchestrations"], titles):
        o["title"] = t
    if st["orch"] is not None:
        st["orch"], st["focus"] = rng.randrange(len(titles)), 0
    st["asks"] = [a for a in st["asks"] if a["orch"] < len(titles)]
    return st, fam


# ----- Examples -----------------------------------------------------------------------------------------------

def batch(mix: str, seed: int, P: dict, fams: list, model: str) -> tuple[list[dict], int]:
    rng = random.Random(f"{mix}-{seed}")
    fam = []
    st = basic(P, rng) if mix == "basic" else lookalike(P, rng) if mix == "lookalike" else None
    if st is None:
        st, fam = family(P, rng, fams)
    scr = cockpits.screen(st)
    facts, tools = scr.facts(), scr.tools()
    ask = "1 answering the open question; " if st["asks"] else ""
    prompt = (MIXES[mix].format(n=SIZE[mix], ask=ask, fam=" / ".join(f'"{t}"' for t in fam))
              + f"\n\nScreen state: {facts}\n\nTools: {json.dumps(tools)}")
    good, bad = [], 0
    for ex in write(SYSTEM, prompt, EXAMPLES, model)["examples"]:
        if ex.get("query") and cockpits.valid(ex["answers"], tools):
            good.append({"system": facts, "query": ex["query"], "tools": tools, "answers": ex["answers"]})
        else:
            bad += 1
    return good, bad


def data(mix: str, n: int, start: int, workers: int, model: str) -> None:
    P, fams = load("pools.json"), load("families.json") if mix == "family" else []
    OUT.mkdir(exist_ok=True)
    lock, tot = threading.Lock(), [0, 0, 0]
    with open(OUT / f"{mix}.jsonl", "a") as f:
        def one(seed: int) -> None:
            try:
                good, bad = batch(mix, seed, P, fams, model)
            except Exception as exc:  # a failed batch is reported and skipped; the rest go on
                with lock:
                    tot[2] += 1
                    print(f"cockpit {seed}: failed: {str(exc)[:200]}", flush=True)
                return
            with lock:
                f.writelines(json.dumps(g, ensure_ascii=False) + "\n" for g in good)
                f.flush()
                tot[0] += len(good)
                tot[1] += bad
                print(f"cockpit {seed}: +{len(good)} (dropped {bad})  total {tot[0]}", flush=True)
        list(ThreadPoolExecutor(workers).map(one, range(start, start + n)))
    print(f"{mix}: {tot[0]} kept, {tot[1]} dropped, {tot[2]} cockpits failed -> {OUT / (mix + '.jsonl')}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("what", choices=["pools", "families", "data"])
    ap.add_argument("mix", nargs="?", choices=list(MIXES))
    ap.add_argument("n", nargs="?", type=int, help="how many cockpits")
    ap.add_argument("--start", type=int, default=0, help="first cockpit seed; use a new range to add more")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--model", default="haiku", help="the writer, as `claude --model` takes it")
    a = ap.parse_args()
    if a.what == "pools":
        pools(a.model)
    elif a.what == "families":
        families(a.model)
    elif a.mix and a.n:
        data(a.mix, a.n, a.start, a.workers, a.model)
    else:
        ap.error("data needs a MIX and N")


if __name__ == "__main__":
    main()
