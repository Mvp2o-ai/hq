"""The three files a Cactus platform fine-tune takes: out/platform/{train,validation,test}.jsonl.

    python voice/training/build.py [FILES...] [--base] [--out DIR]

FILES are generated examples (default: every out/*.jsonl that generate.py wrote). 10% of them, at least 100 when
there are enough, go to validation. --base adds the data the shared model (cockpit-v3) was trained and validated on,
from data/, so a new set extends that model's instead of starting over; `build.py --base` alone rebuilds its files.
The test file is the fresh cockpit (cockpits.FRESH): names that appear in no training data.

Each line is the local shape the platform takes as is ({system, query, tools, answers}) plus a reasoning line. Needle
writes a short reasoning line before every answer, so each example carries one: written here from the labels (the
request words that name each value), never by a model.
"""
from __future__ import annotations

import argparse
import gzip
import json
import random
import re
from pathlib import Path

import cockpits

HERE = Path(__file__).resolve().parent
words = lambda s: re.findall(r"[a-z0-9]+", s.lower())  # noqa: E731


def span(query: str, value: str) -> str | None:
    """The shortest run of request words sharing the most words with value; None when none are shared."""
    q, v = words(query), set(words(value))
    best = None
    for i in range(len(q)):
        for j in range(i + 1, min(len(q), i + 6) + 1):
            hit = len(set(q[i:j]) & v)
            if hit and q[i] in v and q[j - 1] in v:
                key = (hit, -(j - i))
                if not best or key > best[0]:
                    best = (key, " ".join(q[i:j]))
    return best[1] if best else None


def reasoning(query: str, answers: list[dict]) -> str:
    """"'search filters' -> place 'New search filters'; -> count 2", or why nothing fits."""
    if not answers:
        return "no tool does this with what is on screen"
    parts = []
    for c in answers:
        args = c["arguments"]
        if not args:
            parts.append(f"-> {c['name']}")
        for k, v in args.items():
            s = span(query, str(v)) if not isinstance(v, int) else None
            parts.append(f"'{s}' -> {k} '{v}'" if s else f"-> {k} {json.dumps(v)}")
    return "; ".join(parts)


def read(path: Path) -> list[dict]:
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt") as f:
        return [json.loads(line) for line in f if line.strip()]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("files", nargs="*", type=Path)
    ap.add_argument("--base", action="store_true", help="add cockpit-v3's own train and validation data")
    ap.add_argument("--out", type=Path, default=HERE / "out" / "platform")
    a = ap.parse_args()
    files = a.files or sorted(p for p in (HERE / "out").glob("*.jsonl"))
    new = [r for p in files for r in read(p)]
    for r in new:
        r["reasoning"] = reasoning(r["query"], r["answers"])
    random.Random(7).shuffle(new)
    k = min(max(100, len(new) // 10), len(new) // 5)
    val, train = new[:k], new[k:]
    if a.base:
        train = read(HERE / "data" / "train.jsonl.gz") + train
        val = read(HERE / "data" / "validation.jsonl.gz") + val
    if not train:
        ap.error("no examples: generate some (generate.py data ...) or pass --base")
    random.Random(12).shuffle(train)
    test = [{**r, "reasoning": reasoning(r["query"], r["answers"])} for r in cockpits.fresh_rows()]
    a.out.mkdir(parents=True, exist_ok=True)
    for name, rows in (("train", train), ("validation", val), ("test", test)):
        path = a.out / f"{name}.jsonl"
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
        print(f"{name:10} {len(rows):5} examples  {path.stat().st_size / 1e6:5.1f} MB  "
              f"do-nothing {sum(not r['answers'] for r in rows)}  -> {path}")
    for r in train[:5] + [r for r in train if not r["answers"]][:2]:
        print(f"  {r['query']!r:50} | {r['reasoning']}")


if __name__ == "__main__":
    main()
