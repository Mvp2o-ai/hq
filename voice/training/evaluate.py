"""Score a model on this Mac (free, no platform run): the fresh cockpit and any platform files, by kind of command,
and how well its confidence tells right answers from wrong ones.

    python voice/training/evaluate.py MODEL [FILES...] [--out rows.json]

MODEL is a .cact file, or `base` for untuned needle-3. FILES are jsonl in the platform shape (each row its own
cockpit), e.g. out/platform/validation.jsonl. Needs the `cactus` package (hq's voice install has it).

The cockpit acts on a command only above a confidence threshold (`threshold` and `threshold_effects` in
~/.hq/voice.json); the table at the end shows, for each threshold, how many right answers would act and how many
wrong ones would get through.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import time
from collections import defaultdict
from pathlib import Path

import cockpits


def read(path: Path) -> list[dict]:
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt") as f:
        return [json.loads(line) for line in f if line.strip()]


def run(weights: str | None, rows: list[dict], part: str) -> list[dict]:
    import cactus
    out, agent, key = [], None, None
    for r in rows:
        if (r["system"], json.dumps(r["tools"])) != key:     # one agent per cockpit
            if agent:
                agent.close()
            agent = cactus.Cactus(tools=r["tools"], system=r["system"], weights=weights, stateless=True)
            key = (r["system"], json.dumps(r["tools"]))
        t = time.perf_counter()
        got = agent.complete(r["query"])
        ok = cockpits.norm(got.get("function_calls")) == cockpits.norm(r["answers"])
        out.append({"part": part, "query": r["query"], "category": cockpits.category(r["answers"]), "ok": ok,
                    "want": r["answers"], "got": got.get("function_calls"), "confidence": got.get("confidence"),
                    "ms": round((time.perf_counter() - t) * 1000)})
    if agent:
        agent.close()
    return out


def report(rows: list[dict]) -> None:
    for part in dict.fromkeys(r["part"] for r in rows):
        rs = [r for r in rows if r["part"] == part]
        ms = sorted(r["ms"] for r in rs)
        print(f"\n{part}: {sum(r['ok'] for r in rs)}/{len(rs)} right, median {ms[len(ms) // 2]} ms")
        per = defaultdict(lambda: [0, 0])
        for r in rs:
            per[r["category"]][0] += r["ok"]
            per[r["category"]][1] += 1
        for k, (ok, n) in sorted(per.items()):
            print(f"  {k:16} {ok:4}/{n}")
        if part == "fresh":
            for r in rs:
                if not r["ok"]:
                    print(f"  miss {r['query']!r} -> {json.dumps(r['got'])}")
    scored = [(r["ok"], r["confidence"]) for r in rows if r["confidence"] is not None]
    right = sorted(c for ok, c in scored if ok)
    wrong = sorted(c for ok, c in scored if not ok)
    if not right or not wrong:
        print("\nconfidence: " + ("not reported (only platform fine-tunes train it)" if not scored else
                                  "nothing to compare (no wrong answers)"))
        return
    auc = sum((x > y) + 0.5 * (x == y) for x in right for y in wrong) / (len(right) * len(wrong))
    print(f"\nconfidence: AUC {auc:.2f} (1.0 separates perfectly, 0.5 is chance); median right "
          f"{right[len(right) // 2]:.2f}, wrong {wrong[len(wrong) // 2]:.2f}")
    for t in (0.5, 0.6, 0.7, 0.8, 0.85, 0.9, 0.95):
        print(f"  at {t:.2f}: acts on {sum(c >= t for c in right)}/{len(right)} right, "
              f"lets {sum(c >= t for c in wrong)}/{len(wrong)} wrong through")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("model", help="a .cact file, or base")
    ap.add_argument("files", nargs="*", type=Path)
    ap.add_argument("--out", type=Path, help="write every row (query, wanted, got, confidence) here as JSON")
    a = ap.parse_args()
    os.environ.setdefault("CACTUS_TELEMETRY", "0")
    weights = None if a.model == "base" else str(Path(a.model).expanduser())
    rows = run(weights, cockpits.fresh_rows(), "fresh")
    for p in a.files:
        rows += run(weights, read(p), p.name)
    report(rows)
    if a.out:
        a.out.write_text(json.dumps(rows, indent=1))


if __name__ == "__main__":
    main()
