"""Terminals the cockpit owns: one pseudo-terminal per window, outliving any page that shows it.

A Claude window runs `claude attach <id>`: the real Claude Code screen. A shell window runs the
login shell. Output is kept (the last 512 KB) and replayed to a page that connects later.
"""
from __future__ import annotations

import asyncio
import fcntl
import os
import signal
import struct
import subprocess
import termios
import time

KEEP_BYTES = 512 * 1024
MAX_IDLE_ATTACHES = 12      # attach views nobody is watching; the oldest are closed (the session lives on)


def child_env() -> dict[str, str]:
    """The desk speaks as Sam; what runs in its windows must not inherit that or a Claude identity."""
    env = {k: v for k, v in os.environ.items()
           if not (k.startswith("CLAUDE_CODE_") or k in ("CLAUDECODE", "CLAUDE_PID", "HQ_ADDRESS", "HQ_NO_RING"))}
    env.update(TERM="xterm-256color", COLORTERM="truecolor")
    return env


class Term:
    def __init__(self, wid: str, kind: str, argv: list[str], cwd: str, title: str):
        self.wid, self.kind, self.argv, self.cwd, self.title = wid, kind, argv, cwd, title
        self.buf = bytearray()
        self.viewers: set = set()
        self.exit_code: int | None = None
        self.last_viewed = time.monotonic()
        master, slave = os.openpty()
        self._size(slave, 36, 120)
        self.proc = subprocess.Popen(
            argv, cwd=cwd, env=child_env(), stdin=slave, stdout=slave, stderr=slave, close_fds=True,
            start_new_session=True,
            # setsid has already run; make the pty this session's controlling terminal so resizes
            # and Ctrl+C reach the program.
            preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))
        os.close(slave)
        self.fd = master
        os.set_blocking(master, False)
        asyncio.get_running_loop().add_reader(master, self._read)

    @staticmethod
    def _size(fd: int, rows: int, cols: int) -> None:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    @property
    def alive(self) -> bool:
        return self.exit_code is None

    def _read(self) -> None:
        try:
            data = os.read(self.fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            self._ended()
            return
        self.buf += data
        if len(self.buf) > KEEP_BYTES:
            del self.buf[:len(self.buf) - KEEP_BYTES]
        for ws in list(self.viewers):
            asyncio.create_task(_send(ws, data))

    def _ended(self) -> None:
        loop = asyncio.get_running_loop()
        loop.remove_reader(self.fd)
        try:
            os.close(self.fd)
        except OSError:
            pass
        self.exit_code = self.proc.wait()
        for ws in list(self.viewers):
            asyncio.create_task(_send(ws, {"t": "exit", "code": self.exit_code}))

    def write(self, data: bytes) -> None:
        if not self.alive:
            return
        while data:
            try:
                n = os.write(self.fd, data)
            except BlockingIOError:
                time.sleep(0.01)
                continue
            except OSError:
                return
            data = data[n:]

    def resize(self, cols: int, rows: int) -> None:
        if self.alive and 2 <= cols <= 1000 and 2 <= rows <= 500:
            self._size(self.fd, rows, cols)      # the kernel signals the program (SIGWINCH)

    def close(self) -> None:
        if self.alive:
            try:
                os.killpg(self.proc.pid, signal.SIGHUP)
                self.proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass


async def _send(ws, data) -> None:
    try:
        if isinstance(data, (bytes, bytearray)):
            await ws.send_bytes(bytes(data))
        else:
            await ws.send_json(data)
    except (ConnectionError, RuntimeError):
        pass


class Terms:
    def __init__(self):
        self.all: dict[str, Term] = {}
        self._shells = 0

    def get(self, wid: str) -> Term | None:
        return self.all.get(wid)

    def attach(self, session_id: str, handle: str, cwd: str, title: str) -> Term:
        wid = f"claude:{session_id}"
        term = self.all.get(wid)
        if term is None or not term.alive:
            self._trim()
            term = self.all[wid] = Term(wid, "claude", ["claude", "attach", handle], cwd or os.path.expanduser("~"), title)
        return term

    def shell(self, cwd: str) -> Term:
        self._shells += 1
        wid = f"shell:{self._shells}"
        shell = os.environ.get("SHELL", "/bin/zsh")
        cwd = cwd if os.path.isdir(cwd) else os.path.expanduser("~")
        self.all[wid] = Term(wid, "shell", [shell, "-l"], cwd, os.path.basename(cwd) or cwd)
        return self.all[wid]

    def shells(self) -> list[dict]:
        return [{"window": t.wid, "title": t.title, "cwd": t.cwd, "alive": t.alive}
                for t in self.all.values() if t.kind == "shell"]

    def close(self, wid: str) -> None:
        term = self.all.pop(wid, None)
        if term:
            term.close()

    def _trim(self) -> None:
        idle = sorted((t for t in self.all.values() if t.kind == "claude" and not t.viewers),
                      key=lambda t: t.last_viewed)
        for t in idle[:max(0, len(idle) - MAX_IDLE_ATTACHES + 1)]:
            self.close(t.wid)

    def close_all(self) -> None:
        for wid in list(self.all):
            self.close(wid)
