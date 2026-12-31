"""Detached one-turn worker. Replies to the launcher once on stdout, then drains queued prompts in order."""
from __future__ import annotations

import contextlib
import json
import os
import select
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from ..core import HQError
from .oneturn import OneTurn, locked, read, save


def interrupt(proc: subprocess.Popen) -> None:
    # Only signal our own unreaped child, in its own process group.
    if proc.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()


def stream(proc: subprocess.Popen, path: Path, first: bool, timeout: float):
    """Read complete lines, checking for cancellation even when the CLI produces no output."""
    start = time.monotonic()
    check = start
    ready = False
    pending = bytearray()
    while True:
        now = time.monotonic()
        if not ready and now - start > timeout:
            raise HQError("timed out waiting for the chat to start")
        if now >= check and (ready or not first):
            if read(path).get("stopped"):
                return
            check = now + 0.2
        if not select.select([proc.stdout], [], [], 0.2)[0]:
            continue
        chunk = os.read(proc.stdout.fileno(), 65536)
        if not chunk:
            break
        pending.extend(chunk)
        while b"\n" in pending:
            line, _, pending = pending.partition(b"\n")
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict):
                raise HQError("invalid stream-json message")
            if row.get("session_id", path.stem) != path.stem:
                raise HQError("the CLI started a different chat")
            if row.get("is_error") or row.get("type") == "error":
                raise HQError(str(row.get("result") or row.get("error") or "turn failed")[:400])
            if row.get("type") == "system" and row.get("subtype") == "init" and row.get("session_id"):
                ready = True
            yield row
    if pending.strip():
        raise HQError("incomplete stream-json message")


def turn(argv: list[str], prompt: str, cwd: str, path: Path, lease: int, timeout: float) -> None:
    with tempfile.TemporaryFile() as errors, path.with_suffix(".jsonl").open("a", buffering=1) as history:
        proc = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=errors, start_new_session=True, pass_fds=(lease,))
        success = False
        try:
            for row in stream(proc, path, not sys.stdout.closed, timeout):
                if row.get("type") == "user":
                    continue                       # the original prompt is recorded even without a CLI echo
                if row.get("type") == "assistant":
                    row.setdefault("uuid", str(uuid.uuid4()))     # stable id for the last-reply reader
                history.write(json.dumps(row) + "\n")
                if row.get("type") == "system" and row.get("subtype") == "init" and row.get("session_id"):
                    message = {"role": "user", "content": [{"type": "text", "text": prompt}]}
                    history.write(json.dumps({"type": "user", "session_id": path.stem, "message": message}) + "\n")
                    if not sys.stdout.closed:
                        print("ready", flush=True)
                        sys.stdout.close()
                        with locked(path):
                            read(path)                           # wait until the launcher published it
                if row.get("type") == "result" and row.get("subtype") == "success":
                    success = True
            if not success or proc.wait(timeout=5):
                errors.seek(0)
                raise HQError(errors.read(400).decode(errors="replace").strip() or "turn ended without success")
        finally:
            interrupt(proc)
            proc.stdout.close()


def run(lease: int) -> None:
    profile, filename, cwd, prompt, options, fresh = json.load(sys.stdin)
    host, path = OneTurn(profile), Path(filename)
    while True:
        error = None
        try:
            if not fresh:
                host.verify_history(cwd, path.stem)
            argv = host.command("launch" if fresh else "resume", prompt=prompt, session=path.stem, options=options)
            fresh = False
            turn(argv, prompt, cwd, path, lease, profile.get("start_timeout", 30))
        except (HQError, OSError, ValueError, subprocess.SubprocessError) as exc:
            error = " ".join(str(exc).split())[:400] or "turn failed"
        if not sys.stdout.closed:
            os.close(lease)                      # allow an immediate retry after a failed start
            print("start failed:", error or "the CLI did not confirm the chat id", flush=True)
            return
        with locked(path):
            record = read(path)
            if error and not record.get("stopped"):
                record["error"] = error
                save(path, record)
            if record.get("stopped") or error or not record.get("queue"):
                os.close(lease)                      # a simultaneous ring must see idle or be in our queue
                return
            prompt = record["queue"].pop(0)
            save(path, record)


if __name__ == "__main__":
    run(int(sys.argv[1]))
