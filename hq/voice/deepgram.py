"""Deepgram streaming speech to text: the page's 16 kHz PCM16 in, transcript segments out.

Nova-3 marks text final every few seconds or at a pause (`is_final`); each final is one segment for the
segmenter, and interim text keeps a cockpit command open. Keyterms carry the trigger, the submit phrase and the
names on screen, so "hey cockpit" and orchestration titles come back spelled as we say them. The key stays
on this side; the page never sees it.
"""
from __future__ import annotations

import asyncio
import json
from typing import Awaitable, Callable
from urllib.parse import urlencode

import aiohttp

URL = "wss://api.deepgram.com/v1/listen"
KEEPALIVE = 5.0


def keyterms(s: dict, data: dict | None) -> list[str]:
    terms = list(s["trigger"][:1]) + [s["submit"]] + list(s["followups"])
    if data:
        terms += [o["title"] for o in data.get("orchestrations", [])]
        terms += sorted({p["repo"].replace("-", " ") for p in data.get("projects", [])})
    return list(dict.fromkeys(t for t in terms if t))[:50]


def lag_ms(alt: dict, fed_bytes: int) -> int | None:
    """How far a final trails the mic: audio sent so far minus where its last word ends (both from stream start)."""
    words = alt.get("words") or []
    if not words or "end" not in words[-1]:
        return None
    return max(0, round((fed_bytes / 32000 - float(words[-1]["end"])) * 1000))


class Deepgram:
    def __init__(self, key: str, model: str, terms: list[str],
                 on_text: Callable[[str, bool], Awaitable[None]],
                 on_lag: Callable[[int], Awaitable[None]] | None = None):
        self.key, self.model, self.terms, self.on_text, self.on_lag = key, model or "nova-3", terms, on_text, on_lag
        self.fed = 0                                 # bytes of audio sent: 32,000 a second (16 kHz PCM16)
        self.http: aiohttp.ClientSession | None = None
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.tasks: list[asyncio.Task] = []
        self.error: str | None = None

    async def start(self) -> None:
        params = [("model", self.model), ("encoding", "linear16"), ("sample_rate", "16000"), ("channels", "1"),
                  ("interim_results", "true"), ("smart_format", "true"), ("endpointing", "300")]
        params += [("keyterm", t) for t in self.terms]
        self.http = aiohttp.ClientSession()
        self.ws = await self.http.ws_connect(f"{URL}?{urlencode(params)}", headers={"Authorization": f"Token {self.key}"},
                                             heartbeat=20)
        self.tasks = [asyncio.create_task(self._read()), asyncio.create_task(self._keepalive())]

    async def feed(self, pcm: bytes) -> None:
        if self.ws is not None and not self.ws.closed:
            await self.ws.send_bytes(pcm)
            self.fed += len(pcm)

    async def _read(self) -> None:
        assert self.ws is not None
        async for msg in self.ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            d = json.loads(msg.data)
            if d.get("type") != "Results":
                continue
            alts = (d.get("channel") or {}).get("alternatives") or [{}]
            text = alts[0].get("transcript") or ""
            if text:
                await self.on_text(text, bool(d.get("is_final")))
            if d.get("is_final") and self.on_lag is not None:
                ms = lag_ms(alts[0], self.fed)
                if ms is not None:
                    await self.on_lag(ms)
        if self.ws.close_code not in (None, 1000):
            self.error = f"Deepgram closed the stream ({self.ws.close_code})"

    async def _keepalive(self) -> None:
        while self.ws is not None and not self.ws.closed:
            await asyncio.sleep(KEEPALIVE)
            try:
                await self.ws.send_str(json.dumps({"type": "KeepAlive"}))
            except (ConnectionError, RuntimeError):
                return

    async def stop(self) -> None:
        if self.ws is not None and not self.ws.closed:
            try:
                await self.ws.send_str(json.dumps({"type": "CloseStream"}))
                await asyncio.wait_for(self.tasks[0], 2)
            except (asyncio.TimeoutError, ConnectionError, RuntimeError):
                pass
        for t in self.tasks:
            t.cancel()
        if self.ws is not None:
            await self.ws.close()
        if self.http is not None:
            await self.http.close()
