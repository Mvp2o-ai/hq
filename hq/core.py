"""The hq home folder and its durable event log.

One append-only JSONL file, ~/.hq/events.jsonl (HQ_HOME moves the whole folder, which the tests
use). Appends hold an exclusive flock, so concurrent writers get distinct, ordered sequence numbers.
Sequence numbers never reset: there is no rotation.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

EVENTS_FILE = "events.jsonl"
INSTALLED_FILE = "installed.json"     # what hq placed outside its home, so it can refresh or remove it
# Said in every wake and nudge on a timer: agents rarely report on their own, and the cockpit shows what they report.
REPORT = ("If you have made real progress since you last reported, update hq's `progress` and `status` "
          "(the CLI: `hq progress`, `hq status`) before you go on.")


class HQError(Exception):
    """A refusal the user or agent can act on. The CLI prints it and exits 1."""


def home() -> Path:
    path = Path(os.environ.get("HQ_HOME") or Path.home() / ".hq")
    path.mkdir(parents=True, exist_ok=True)
    return path


def installed() -> dict[str, str]:
    """path -> what placed it (`hq setup`, `hq service start listen`), for every file hq put outside ~/.hq."""
    try:
        return json.loads((home() / INSTALLED_FILE).read_text())["files"]
    except (OSError, ValueError, KeyError):
        return {}


def record_installed(path: Path | str, by: str | None) -> None:
    """Write down a file hq placed (`by` says what placed it), or forget it (`by` None)."""
    files = installed()
    if by:
        files[str(path)] = by
    else:
        files.pop(str(path), None)
    (home() / INSTALLED_FILE).write_text(json.dumps({"files": files}, indent=1) + "\n")


def log_path() -> Path:
    return home() / EVENTS_FILE


def now() -> float:
    override = os.environ.get("HQ_NOW")
    return float(override) if override else datetime.now(timezone.utc).timestamp()


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> float:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


_DURATION = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhd])$")
_UNIT = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(value: str) -> float:
    """'90s', '30m', '1h', '1.5h' -> seconds. A bare number is refused: the unit is never guessed."""
    match = _DURATION.match(value.strip().lower())
    if not match:
        raise HQError(f"not a duration: {value!r}. Use a number with s, m, h or d, like 30m or 1h.")
    return float(match.group(1)) * _UNIT[match.group(2)]


def fmt_duration(seconds: float) -> str:
    seconds = int(round(seconds))
    if seconds % 3600 == 0 and seconds >= 3600:
        return f"{seconds // 3600}h"
    if seconds % 60 == 0 and seconds >= 60:
        return f"{seconds // 60}m"
    if seconds >= 3600:
        return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"
    if seconds >= 60:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def _parse_lines(data: bytes) -> list[dict]:
    events = []
    for number, line in enumerate(data.decode("utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError as exc:
            print(f"[hq] skipping malformed line {number} of {log_path()}: {exc}", file=sys.stderr)
    return events


def events() -> list[dict]:
    path = log_path()
    if not path.exists():
        return []
    return _parse_lines(path.read_bytes())


def append(event: dict, check: Callable[[list[dict]], None] | None = None) -> dict:
    """Append one event and return it with its seq and ts.

    `check` runs under the lock with every event so far and raises HQError to refuse the write.
    That makes check-then-write atomic (a claim can only win once).
    """
    with log_path().open("ab+") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            f.seek(0)
            existing = _parse_lines(f.read())
            if check is not None:
                check(existing)
            seq = max((e.get("seq", 0) for e in existing), default=0) + 1
            record = {"seq": seq, "ts": iso(now()), **event}
            f.seek(0, os.SEEK_END)
            f.write((json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
            return record
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
