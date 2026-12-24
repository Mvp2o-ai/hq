"""WS /ws/voice: one per page. The page sends its view and transcript segments (from Chrome's speech recognizer
for now); this side segments them and sends back what to do.

  in:  binary frames: 16 kHz PCM16 mic audio, streamed to Deepgram when it is the provider
       {"type": "view", view, orch, focus, session, window, max}
       {"type": "transcript", "text", "final": bool}
       {"type": "ran", "id", "name", "args", "result"}  a voice command ran (a scroll opens the follow-up window);
                                                  what the page says it did is logged under the command's id
       {"type": "outcome", "id", "what", "command", "meant", "after"}  what the person did after voice command `id`
                                                  (ran, picked, dismissed, wrong with what they `meant`, followed by
                                                  `command`): the loop's labels
       {"type": "settings.set", "settings": {...}}  changes from the popover; saved, applied to the next segment
  out: {"type": "settings", settings}             on connect and after a change (keys only as set / not set)
       {"type": "settings.error", "text"}         a change was refused; nothing was saved
       {"type": "lag", "ms"}                      Deepgram: the last word's end to its final text
       {"type": "dictate", "text"} | {"type": "submit"} | {"type": "mode", ...} | {"type": "note", "text"}
       {"type": "resolving", "said", "via"?}       via: the reasoner asked after Needle would not act
       {"type": "calls", "id", "said", "commands", "confidence", "ms", "act", "by"}
           act true: run them now; false: show "Did you mean" with them, run on a click
       {"type": "nomatch", "id", "said", "notes", "by"}
       {"type": "wrong", "meant"}                 "that was wrong[, …]": mark the last voice command wrong
"""
from __future__ import annotations

import asyncio
import json
import time

from aiohttp import WSMsgType, web

from ..core import HQError
from . import learn
from . import settings as settings_mod
from .deepgram import Deepgram, keyterms
from .resolver import Resolver
from .segmenter import Segmenter

TICK = 0.1


def resolver_for(desk) -> Resolver:
    if getattr(desk, "voice", None) is None:
        desk.voice = Resolver(settings_mod.load())
    return desk.voice


async def handle(desk, request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    s = settings_mod.load()
    seg = Segmenter(s)
    resolver = resolver_for(desk)
    resolver.s = s
    view: dict = {"view": "wall"}
    last_scroll: dict | None = None
    clock = time.monotonic
    dg: Deepgram | None = None

    async def send(msg: dict) -> None:
        if not ws.closed:
            await ws.send_str(json.dumps(msg))

    async def command(text: str) -> None:
        nonlocal last_scroll
        await send({"type": "resolving", "said": text})
        data = getattr(desk, "last_state", None) or await asyncio.to_thread(desk.build_state)
        try:
            r = await asyncio.to_thread(resolver.resolve, text, data, dict(view))
        except Exception as exc:                 # a model problem must not take the page's voice down
            await send({"type": "nomatch", "said": text, "notes": [f"resolver failed: {exc}"]})
            return
        if r["fallback_due"]:                    # Needle would not act: the reasoner gets the same words and screen
            await send({"type": "resolving", "said": text, "via": resolver.s.get("fallback")})
            try:
                r = await asyncio.to_thread(resolver.fallback, r)
            except Exception as exc:             # keep Needle's answer (it asks "Did you mean") and say why
                r = {**r, "notes": [*r["notes"], f"fallback failed: {exc}"]}
        if not r["commands"]:
            await send({"type": "nomatch", "id": r["id"], "said": text, "notes": r["notes"],
                        "confidence": r["confidence"], "by": r["by"]})
            return
        scrolls = [a for n, a in r["commands"] if n == "view.scroll"]
        if scrolls and r["act"]:
            last_scroll = scrolls[-1]
        await send({"type": "calls", **{k: r[k] for k in ("id", "said", "commands", "notes", "confidence", "ms", "act",
                                                          "reasoning", "by")}})

    async def followup(which: str) -> None:
        nonlocal last_scroll
        if last_scroll is None:
            return
        args = dict(last_scroll)
        if which == "more":
            if args["direction"] not in ("up", "down"):
                await send({"type": "note", "text": "“A little more” follows only an up or down scroll."})
                return
            args = {"direction": args["direction"], "amount": "lines", "count": 5}
        await send({"type": "calls", "said": which, "commands": [["view.scroll", args]], "notes": [],
                    "confidence": None, "ms": 0, "act": True, "followup": True})

    async def learning(kind: str) -> None:
        """The Voice settings' Learning section: status, start a round (the person's click spends a Cactus run), revert."""
        try:
            if kind == "learn.start":
                await asyncio.to_thread(learn.start)
            elif kind == "learn.revert":
                await asyncio.to_thread(learn.revert)
                resolver.s = settings_mod.load()
            await send({"type": "learn", **await asyncio.to_thread(learn.status)})
        except HQError as exc:
            await send({"type": "learn", "error": str(exc), **await asyncio.to_thread(learn.status)})

    async def phrase(a: dict) -> None:
        """A fixed phrase runs as said, without a model: nothing to resolve, so nothing to learn from."""
        if a["which"] == "wrong":
            await send({"type": "wrong", "meant": a["rest"]})
        elif not a["rest"]:
            await send({"type": "note", "text": "Say the message after “message all orchestrators”."})
        else:
            await send({"type": "calls", "id": None, "said": a["text"], "notes": [], "confidence": None, "ms": 0,
                        "act": True, "by": "phrase", "commands": [["leads.message", {"message": a["rest"]}]]})

    async def apply(actions: list[dict]) -> None:
        for a in actions:
            if a["type"] == "command":
                asyncio.create_task(command(a["text"]))
            elif a["type"] == "phrase":
                await phrase(a)
            elif a["type"] == "followup":
                await followup(a["which"])
            else:
                await send(a)

    async def ticker() -> None:
        while not ws.closed:
            await apply(seg.tick(clock()))
            await asyncio.sleep(TICK)

    async def heard(text: str, final: bool) -> None:
        await apply(seg.final(text, clock()) if final else seg.interim(text, clock()))
        if not final:
            await send({"type": "interim", "text": text})

    async def restart_deepgram() -> None:
        nonlocal dg
        if dg is not None:
            old, dg = dg, None                   # the next audio frame starts one with the new settings
            await old.stop()

    async def set_settings(patch) -> None:
        nonlocal s
        try:
            new = settings_mod.update(s, patch if isinstance(patch, dict) else {})
        except ValueError as exc:
            await send({"type": "settings.error", "text": str(exc)})
            return
        speech = lambda x: (x["provider"], x["deepgram"], x["trigger"][:1], x["submit"], list(x["followups"]))
        restart = speech(new) != speech(s)
        settings_mod.save(new)
        s = new
        seg.configure(s)
        resolver.s = s
        if restart:
            await restart_deepgram()
        await send({"type": "settings", "settings": settings_mod.public(s)})

    async def audio(pcm: bytes) -> None:
        nonlocal dg
        if dg is None:
            if s["provider"] != "deepgram" or not s["deepgram"].get("key"):
                return
            dg = Deepgram(s["deepgram"]["key"], s["deepgram"].get("model"), keyterms(s, getattr(desk, "last_state", None)), heard,
                          lambda ms: send({"type": "lag", "ms": ms}))
            try:
                await dg.start()
            except Exception as exc:
                await send({"type": "note", "text": f"Deepgram did not connect: {exc}"})
                return
        await dg.feed(pcm)

    await send({"type": "settings", "settings": settings_mod.public(s)})
    task = asyncio.create_task(ticker())
    try:
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                await audio(msg.data)
                continue
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                d = json.loads(msg.data)
            except ValueError:
                continue
            kind = d.get("type")
            if kind == "view":
                view = {k: d.get(k) for k in ("view", "orch", "focus", "session", "window", "max")}
            elif kind == "transcript":
                text = str(d.get("text") or "")
                await apply(seg.final(text, clock()) if d.get("final") else seg.interim(text, clock()))
            elif kind == "settings.set":
                await set_settings(d.get("settings"))
            elif kind in ("learn.status", "learn.start", "learn.revert"):
                await learning(kind)
            elif kind == "outcome" and isinstance(d.get("id"), str):
                resolver.outcome(d["id"], {k: d.get(k) for k in ("what", "command", "meant", "after")})
            elif kind == "ran":
                if isinstance(d.get("id"), str):         # what the page did, next to what was resolved
                    resolver.log({"id": d["id"], "ran": {k: d.get(k) for k in ("name", "args", "result")}})
                if d.get("name") == "view.scroll":
                    seg.scrolled(clock())
                    if d.get("args"):
                        last_scroll = d["args"]
                else:
                    seg.cancel_followups()
    finally:
        task.cancel()
        if dg is not None:
            await dg.stop()
    return ws
