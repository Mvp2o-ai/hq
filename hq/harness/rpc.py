"""A JSON-RPC 2.0 client over a WebSocket on a unix socket, standard library only: how hq speaks to an
app-server daemon (appserver.py). One connection per use; requests are answered in order of their ids, and
notifications that arrive meanwhile are kept in `notes`."""
from __future__ import annotations

import base64
import json
import os
import socket
import struct

from ..core import HQError


class Client:
    def __init__(self, path: str, client_name: str, version: str, timeout: float = 15):
        self.path, self.n, self.notes, self.buf = path, 0, [], b""
        self.s = socket.socket(socket.AF_UNIX)
        self.s.settimeout(timeout)
        try:
            self.s.connect(path)
            key = base64.b64encode(os.urandom(16)).decode()
            self.s.sendall((f"GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
            while b"\r\n\r\n" not in self.buf:
                chunk = self.s.recv(4096)
                if not chunk:
                    raise HQError(f"{path} closed during the WebSocket handshake.")
                self.buf += chunk
        except OSError as exc:
            self.s.close()
            raise HQError(f"cannot reach {path}: {exc}") from exc
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status:
            self.s.close()
            raise HQError(f"{path} refused the WebSocket: {status.decode(errors='replace')}")
        try:
            self.call("initialize", {"clientInfo": {"name": client_name, "version": version}})
            self.notify("initialized")
        except HQError:
            self.s.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self) -> None:
        try:
            self._frame(0x8, b"")
        except OSError:
            pass
        self.s.close()

    def notify(self, method: str, params: dict | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {})})

    def call(self, method: str, params: dict | None = None):
        """The result of one request; HQError for an error reply or a dropped connection."""
        self.n += 1
        self._send({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}})
        while True:
            m = self._message()
            if m.get("id") == self.n and ("result" in m or "error" in m):
                if "error" in m:
                    err = m["error"] or {}
                    raise HQError(f"{method}: {err.get('message') or err}")
                return m["result"]
            if "method" in m and "id" in m:
                # a request from the server (an approval, say): hq answers none, so say so
                self._send({"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32601, "message": "not handled"}})
            else:
                self.notes.append(m)

    # ----- WebSocket framing (RFC 6455): client frames are masked ------------------

    def _send(self, obj: dict) -> None:
        try:
            self._frame(0x1, json.dumps(obj).encode())
        except OSError as exc:
            raise HQError(f"lost {self.path}: {exc}") from exc

    def _frame(self, op: int, data: bytes) -> None:
        n, mask = len(data), os.urandom(4)
        size = bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack(">H", n) if n < 65536 \
            else bytes([0x80 | 127]) + struct.pack(">Q", n)
        self.s.sendall(bytes([0x80 | op]) + size + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _need(self, k: int) -> None:
        while len(self.buf) < k:
            try:
                chunk = self.s.recv(65536)
            except OSError as exc:
                raise HQError(f"lost {self.path}: {exc}") from exc
            if not chunk:
                raise HQError(f"{self.path} closed the connection.")
            self.buf += chunk

    def _message(self) -> dict:
        """The next text message, joined from its fragments; pings are answered, other frames skipped."""
        parts: list[bytes] = []
        while True:
            self._need(2)
            fin, op, n, off = self.buf[0] & 0x80, self.buf[0] & 0x0F, self.buf[1] & 0x7F, 2
            if n == 126:
                self._need(4)
                n, off = struct.unpack(">H", self.buf[2:4])[0], 4
            elif n == 127:
                self._need(10)
                n, off = struct.unpack(">Q", self.buf[2:10])[0], 10
            self._need(off + n)
            payload, self.buf = self.buf[off:off + n], self.buf[off + n:]
            if op == 0x8:
                raise HQError(f"{self.path} closed the connection.")
            if op == 0x9:
                self._frame(0xA, payload)
                continue
            if op in (0x1, 0x0):
                parts.append(payload)
                if fin:
                    try:
                        return json.loads(b"".join(parts))
                    except ValueError:
                        parts = []
