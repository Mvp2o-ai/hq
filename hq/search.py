"""Read-only orchestration search over one snapshot of the HQ log."""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from datetime import date

from . import core, state
from .core import HQError

# Split identifiers like orch_search and orch-search into the same Unicode words.
_WORD = re.compile(r"[^\W_]+")
_TIMELINE = {
    "message": ("title", "body"), "progress": ("note",), "status": ("note",),
    "ask": ("question",), "pause": ("reason",), "done": ("summary",),
    "orch.end": ("summary",), "orch.remove": ("summary",), "review": ("note",),
}


def _day(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        if date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise HQError(f"invalid date {value!r}. Use YYYY-MM-DD.")


def _excerpt(text: str, terms: set[str]) -> str:
    text = " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", text).split())
    if len(text) <= 160:
        return text
    pos = next((m.start() for m in _WORD.finditer(text) if m[0].casefold() in terms), 0)
    start = min(max(pos - 50, 0), len(text) - 160)
    return ("…" if start else "") + text[start:start + 160] + ("…" if start + 160 < len(text) else "")


def _rank(docs: dict[str, list[str]], terms: set[str]) -> dict[str, tuple[float, str]]:
    """BM25 for one field. A long timeline shouldn't dilute a short title match.
    Count only query terms and keep one representative passage per hit."""
    lengths, hits, df = {}, {}, Counter()
    for oid, passages in docs.items():
        counts, length = Counter(), 0
        best, coverage = "", 0
        for text in passages:
            words = _WORD.findall(text.casefold())
            length += len(words)
            matches = [w for w in words if w in terms]
            if matches:
                counts.update(matches)
                distinct = len(set(matches))
                if distinct > coverage:
                    best, coverage = text, distinct
        lengths[oid] = length
        if counts:
            hits[oid] = counts, best
            df.update(counts.keys())

    if not hits:
        return {}
    n = len(docs)
    avg = sum(lengths.values()) / n
    idf = {w: math.log1p((n - freq + 0.5) / (freq + 0.5)) for w, freq in df.items()}
    k1, b = 1.2, 0.75
    ranked = {}
    for oid, (counts, best) in hits.items():
        norm = k1 * (1 - b + b * lengths[oid] / avg)
        score = sum(idf[w] * tf * (k1 + 1) / (tf + norm) for w, tf in counts.items())
        ranked[oid] = score, best
    return ranked


def search(query: str, *, project: str | None = None, health: str | None = None,
           since: str | None = None, until: str | None = None, limit: int = 10) -> dict:
    words = _WORD.findall(query.casefold())
    terms = set(words)
    if not terms:
        raise HQError("give at least one keyword to search for.")
    if not 1 <= limit <= 50:
        raise HQError("--limit must be between 1 and 50.")
    since, until = _day(since), _day(until)
    if since and until and since > until:
        raise HQError("--since must be on or before --until.")

    snap = state.snapshot()
    rows, titles, descriptions, timelines = {}, {}, {}, {}
    for oid, o in snap.orchs.items():
        started = core.iso(o.started)
        if (since and started[:10] < since) or (until and started[:10] > until):
            continue
        if project and project != o.lead.partition("/")[0] and not any(
                m.project == project for m in o.members.values()):
            continue
        label = state.health(snap, o)
        if health and label != health:
            continue
        rows[oid] = {"id": oid, "title": _excerpt(o.title, terms), "lead": o.lead,
                     "started": started, "health": label}
        titles[oid], descriptions[oid], timelines[oid] = [o.title], [o.description], []

    for e in snap.events:
        oid = e.get("orch")
        if oid in timelines:
            for key in _TIMELINE.get(e.get("kind"), ()):
                if e.get(key):
                    timelines[oid].append(e[key])

    scores = defaultdict(float)
    snippets = {}
    for docs, weight in ((titles, 4), (descriptions, 2), (timelines, 1)):
        for oid, (score, passage) in _rank(docs, terms).items():
            scores[oid] += weight * score
            snippets.setdefault(oid, passage)

    def order(oid):
        # A review or follow-up can repeat the original title many times.
        o = snap.orchs[oid]
        exact = _WORD.findall(o.title.casefold()) == words
        return not exact, -scores[oid], -o.started, oid

    ordered = sorted(scores, key=order)
    results = []
    for oid in ordered[:limit]:
        snippet = _excerpt(snippets[oid], terms)
        results.append({**rows[oid], "snippet": snippet, "score": round(scores[oid], 6)})
    return {"total": len(ordered), "results": results}
