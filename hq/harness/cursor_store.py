"""Check Cursor's native history before asking it to resume.

cursor-agent 2026.10.01 can silently initialize an empty database on --resume. Its SQLite
store uses the hash of the absolute workspace path and hex-encoded JSON metadata (key 0).
Read only the checkpoint pointer and verify its target exists. Never modify or export the store.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path

from ..core import HQError


def verify(cwd: str, sid: str, env: Mapping[str, str] = os.environ) -> None:
    """`env` says where the CLI keeps its config: the chat's pinned environment, not the asker's."""
    xdg = env.get("XDG_CONFIG_HOME")
    home = Path(env["HOME"]) if env.get("HOME") else Path.home()
    config = env.get("CURSOR_CONFIG_DIR") or (Path(xdg) / "cursor" if xdg else home / ".cursor")
    folder = Path(cwd) / config
    workspace = hashlib.md5(cwd.encode(), usedforsecurity=False).hexdigest()
    path = folder / "chats" / workspace / sid / "store.db"
    if not path.is_file():
        raise HQError(f"Cursor has no native chat store for {sid} in {cwd}.")
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT value FROM meta WHERE key = '0'").fetchone()
            meta = json.loads(bytes.fromhex(row[0])) if row else {}
            if not isinstance(meta, dict) or meta.get("agentId") != sid:
                raise HQError(f"Cursor chat identity mismatch for {sid}.")
            root = meta.get("latestRootBlobId")
            if not root or not db.execute("SELECT 1 FROM blobs WHERE id = ? AND length(data) > 0", (root,)).fetchone():
                raise HQError(f"Cursor has no saved checkpoint for {sid}.")
    except (sqlite3.Error, ValueError, TypeError) as exc:
        raise HQError(f"cannot verify Cursor history for {sid}: {exc}") from exc
