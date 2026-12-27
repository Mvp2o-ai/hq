"""Questions left hanging: a member whose turn ended needing the person, with no ask filed, gets one filed for it.

Claude Code marks a background session `blocked` when its turn ended waiting on the person; the cockpit shows
the member as Needs you. An agent should end such a turn with `hq ask`. When it does not, the question is only
in its transcript, and `asks`, what the person and their assistant scan, misses it. The sweep files it: an ask
from that member to the person, blocking, its last message as the question, marked `auto`. Answering it
reaches and wakes the member like any answer. Nothing is rung, and nobody is nudged.

Once per turn: the ask names the transcript line it came from (`auto`), and that line is never filed again,
answered or not. Skipped: a member that stood down, paused, or already has an open question.
The cockpit runs it on its refresh, and `hq asks` before it lists, so a scan of the asks is accurate.
"""
from __future__ import annotations

from . import address as addr
from . import core, harness, state
from .core import HQError

MAX_QUESTION = 2000          # characters of the last message kept as the question


def hanging(snap: state.Snapshot | None = None) -> list[dict]:
    """File an ask for each member left hanging; return the asks written."""
    snap = state.snapshot() if snap is None else snap
    filed = []
    for o in snap.orchs.values():
        if not o.active or o.queued:
            continue
        for m in o.members.values():
            if m.done or m.paused or any(a["from"] == m.address for a in snap.asks):
                continue
            live = snap.session(m.session)
            if live is None or live.state != "blocked" or live.process in ("busy", "waiting"):
                continue                     # waiting: a permission prompt, which the cockpit shows as it is
            try:
                path = harness.adapter(live.harness).transcript(live.session)
            except HQError:
                continue
            said = harness.last_reply(path) if path else None
            if not said:
                continue
            key = f"{live.session}:{said[0]}"

            def check(events: list[dict], who: str = m.address, key: str = key) -> None:
                if any(e.get("kind") == "ask" and e.get("auto") == key for e in events):
                    raise HQError("already filed")
                if any(a["from"] == who for a in state.open_asks(events)):
                    raise HQError("it asked")
            try:
                filed.append(core.append({"kind": "ask", "from": m.address, "to": addr.HUMAN, "orch": o.id,
                                          "question": said[1][:MAX_QUESTION], "choices": [], "blocking": True,
                                          "auto": key}, check))
            except HQError:
                continue
    return filed
