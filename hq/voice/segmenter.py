"""Transcript segments in, what to do with them out. Pure: the caller passes the time (seconds).

Everything said is dictation to the focused window unless a sentence starts with the trigger ("hey cockpit").
The rules:
  - the trigger counts only at the start of a segment or of a sentence in it (after . ! ?), so "Sounds good. Hey
    cockpit, go back" dictates "Sounds good." and runs the rest; inside a sentence it is dictated;
  - a segment ending in the trigger's first word(s) holds them back until the next segment or `hold_split`, so a
    trigger split across two segments never lands in a prompt;
  - after the trigger, the command ends `command_pause` after its last word (interim words count), or at once
    when it ends in the submit phrase; with no word within `trigger_lapse`, it lapses back to dictation;
  - "submit now" submits only when it ends a segment and nothing follows within `submit_wait`; otherwise it is
    dictated as words. Pauses never submit;
  - a command that starts with one of the fixed `phrases` goes out as that phrase and the words after it, never
    to a model; a message ("message all orchestrators …") ends `message_pause` after its last word, not
    `command_pause`, since a message has pauses in it;
  - within `followup_window` of a scroll, a segment that is exactly a follow-up phrase repeats it;
  - control characters never reach the window.

Actions out: {"type": "dictate", "text"}, {"type": "submit"}, {"type": "command", "text"},
{"type": "phrase", "which", "rest", "text"}, {"type": "followup", "which"}, {"type": "mode", "mode", "words"},
{"type": "note", "text"}.
"""
from __future__ import annotations

import re

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def clean(text: str) -> str:
    return " ".join(_CONTROL.sub(" ", text).split())


def norm(token: str) -> str:
    return re.sub(r"[^a-z0-9']", "", token.lower().replace("’", "'"))


def words(phrase: str) -> list[str]:
    return [w for w in (norm(t) for t in phrase.split()) if w]


class Segmenter:
    def __init__(self, settings: dict):
        self.configure(settings)
        self.mode = "dictate"
        self.cmd: list[str] = []
        self.cmd_start = 0.0
        self.last_word = 0.0
        self.held: tuple[list[str], float] | None = None          # trigger prefix held back, since when
        self.pending: tuple[list[str], list[str], float] | None = None   # (before submit, all words, when)
        self.scroll_until = -1.0

    def configure(self, s: dict) -> None:
        self.s = s
        self.triggers = [words(t) for t in s["trigger"] if words(t)]
        self.submit = words(s["submit"])
        self.followups = {tuple(words(k)): v for k, v in s["followups"].items()}
        self.phrases = [(words(k), v) for k, v in s.get("phrases", {}).items() if words(k)]

    # ----- inputs ------------------------------------------------------------------------------

    def interim(self, text: str, t: float) -> list[dict]:
        if not clean(text):
            return []
        out = self._flush_pending()
        if self.held:
            self.held = (self.held[0], t)                # words are still coming; the next final decides
        if self.mode == "command":
            self.last_word = t
            out.append(self._mode(interim=clean(text)))
        return out

    def final(self, text: str, t: float) -> list[dict]:
        tokens = clean(text).split()
        if not tokens:
            return []
        out = self._flush_pending()
        if self.held:
            tokens = self.held[0] + tokens
            self.held = None
        if self.mode == "command":
            self.cmd += tokens
            self.last_word = t
            return out + self._maybe_fast_fire()
        if t <= self.scroll_until:
            which = self.followups.get(tuple(w for w in map(norm, tokens) if w))
            if which:
                return out + [{"type": "followup", "which": which}]
        at = self._trigger_at_sentence_start(tokens)
        if at is not None:
            start, rest = at
            if start:
                out.append({"type": "dictate", "text": " ".join(tokens[:start])})
            self.mode, self.cmd, self.cmd_start, self.last_word = "command", rest, t, t
            return out + [self._mode()] + self._maybe_fast_fire()
        k = self._trigger_prefix_at_end(tokens)
        if k:
            self.held = (tokens[-k:], t)
            tokens = tokens[:-k]
        if tokens and self._ends_with(tokens, self.submit):
            n = self._count_tail(tokens, self.submit)
            self.pending = (tokens[:-n], tokens, t)
            return out
        if tokens:
            out.append({"type": "dictate", "text": " ".join(tokens)})
        return out

    def tick(self, t: float) -> list[dict]:
        out: list[dict] = []
        if self.held and t - self.held[1] >= self.s["hold_split"]:
            out.append({"type": "dictate", "text": " ".join(self.held[0])})
            self.held = None
        if self.pending and t - self.pending[2] >= self.s["submit_wait"]:
            before = self.pending[0]
            self.pending = None
            if before:
                out.append({"type": "dictate", "text": " ".join(before)})
            out.append({"type": "submit"})
        if self.mode == "command":
            if not self.cmd and t - self.cmd_start >= self.s["trigger_lapse"]:
                self.mode = "dictate"
                out += [{"type": "note", "text": "Cockpit command lapsed: nothing was said after it."}, self._mode()]
            elif self.cmd and t - self.last_word >= self._pause():
                out += self._fire()
        return out

    def scrolled(self, t: float) -> None:
        """A scroll just ran: follow-ups count until followup_window from now."""
        self.scroll_until = t + self.s["followup_window"]

    def cancel_followups(self) -> None:
        self.scroll_until = -1.0

    # ----- helpers -----------------------------------------------------------------------------

    def _mode(self, interim: str = "") -> dict:
        return {"type": "mode", "mode": self.mode, "words": " ".join(self.cmd), "interim": interim}

    def _phrase(self) -> tuple[str, list[str]] | None:
        """(which fixed phrase the command starts with, the words after it), the longest that fits."""
        for phrase, which in sorted(self.phrases, key=lambda p: -len(p[0])):
            n = self._count_head(self.cmd, phrase)
            if n:
                return which, self.cmd[n:]
        return None

    def _pause(self) -> float:
        hit = self._phrase()
        return self.s.get("message_pause", 4.0) if hit and hit[0] == "message_all" else self.s["command_pause"]

    def _fire(self) -> list[dict]:
        text = " ".join(self.cmd)
        hit = self._phrase()
        self.mode, self.cmd = "dictate", []
        if hit:
            rest = " ".join(hit[1]).lstrip(" ,.:;-").strip()
            return [{"type": "phrase", "which": hit[0], "rest": rest, "text": text}, self._mode()]
        return [{"type": "command", "text": text}, self._mode()]

    def _maybe_fast_fire(self) -> list[dict]:
        if self.cmd and self._ends_with(self.cmd, self.submit):
            n = self._count_tail(self.cmd, self.submit)
            self.cmd = self.cmd[:-n]
            if self.cmd:
                return self._fire()
        return [self._mode()] if self.mode == "command" else []

    def _flush_pending(self) -> list[dict]:
        """Words followed "submit now", so it was part of the sentence: dictate it as words."""
        if not self.pending:
            return []
        tokens = self.pending[1]
        self.pending = None
        return [{"type": "dictate", "text": " ".join(tokens)}]

    def _trigger_at_sentence_start(self, tokens: list[str]) -> tuple[int, list[str]] | None:
        """(where the trigger starts, the words after it), for the first sentence that starts with it."""
        for i in range(len(tokens)):
            if i and not tokens[i - 1].endswith((".", "!", "?")):
                continue
            for trig in self.triggers:
                n = self._count_head(tokens[i:], trig)
                if n:
                    return i, tokens[i + n:]
        return None

    def _trigger_prefix_at_end(self, tokens: list[str]) -> int:
        """How many trailing tokens are the start of a trigger spelling (but not all of it)."""
        best = 0
        for trig in self.triggers:
            for k in range(len(trig) - 1, 0, -1):
                n = self._count_tail(tokens, trig[:k])
                if n:
                    best = max(best, n)
                    break
        return best

    @staticmethod
    def _count_head(tokens: list[str], phrase: list[str]) -> int:
        """Tokens at the start that spell phrase (punctuation-only tokens skipped); 0 if they don't."""
        i = got = 0
        while i < len(tokens) and got < len(phrase):
            w = norm(tokens[i])
            if w:
                if w != phrase[got]:
                    return 0
                got += 1
            i += 1
        return i if got == len(phrase) else 0

    @classmethod
    def _count_tail(cls, tokens: list[str], phrase: list[str]) -> int:
        return cls._count_head(tokens[::-1], phrase[::-1])

    @classmethod
    def _ends_with(cls, tokens: list[str], phrase: list[str]) -> bool:
        return bool(phrase) and cls._count_tail(tokens, phrase) > 0
