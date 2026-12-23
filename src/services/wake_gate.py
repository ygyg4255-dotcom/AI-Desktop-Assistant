"""Wake-word gate for the voice pipeline (Qt-free, no I/O, unit-testable).

Utterances are ignored unless they start with the wake word ("ultron" and common
STT variants). Two things open the gate without a wake word:

* ``arm_direct()`` (the global Alt+R hotkey): the next utterance is accepted as-is.
* a bare wake word ("Ultron"): a short active-listening window (``ACTIVE_WINDOW_S``)
  in which the next utterance is accepted as-is.

Both are single-use and expire, so stray speech later is ignored again.
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Callable

ACTIVE_WINDOW_S = 6.0   # listening window after a bare wake word
DIRECT_WINDOW_S = 30.0  # how long an Alt+R arm stays valid if nothing is said

_VARIANTS = (
    r"ultron|altron|altran|ultran|eltron|oltron|al\s+tron|el\s+tron|ul\s+tron|"
    r"الترون|ألترون|إلترون|آلترون|أولترون|اولترون"
)
_FILLERS = "hey|hi|hello|ok|okay|yo"
_NAMES = ("ultron", "altron", "الترون")
_ALEF = str.maketrans("أإآ", "ااا")
_NEAR = 0.75  # "الديرون", "ألتر" and "Alt-Run" pass, "التلفزيون" and "election" do not
# Wake word must open the utterance (optionally after a greeting/filler).
_LEADING_WAKE = re.compile(
    rf"^[\s,.!?،؟\"'-]*(?:(?:{_FILLERS})[\s,]+)?(?:{_VARIANTS})(?![\w؀-ۿ])",
    re.IGNORECASE,
)
_TRIM = " ,.:;!?،؟-\t\n"

ACTION_IGNORE = "ignore"
ACTION_ACK = "ack"   # wake word only: acknowledge, window opened
ACTION_RUN = "run"   # forward ``query`` to the agent


def strip_wake_word(text: str) -> tuple[bool, str]:
    """(starts_with_wake_word, command_with_wake_word_removed). Case-insensitive."""
    if not text:
        return False, ""
    match = _LEADING_WAKE.match(text)
    if not match:
        return False, ""
    return True, text[match.end():].strip(_TRIM)


def sounds_like_wake_word(text: str) -> bool:
    """Loose check for what may be uploaded to Groq: the small local model often misspells the name.
    ``WakeGate.evaluate`` still decides on the final text, so a wrong guess here only costs one upload."""
    if strip_wake_word(text)[0]:
        return True
    words = re.findall(r"\w+", (text or "").lower().translate(_ALEF))
    if words and words[0] in _FILLERS.split("|"):
        words = words[1:]
    heard = {words[0], "".join(words[:2])} if words else set()
    return any(SequenceMatcher(None, name, h).ratio() >= _NEAR for name in _NAMES for h in heard)


@dataclass(frozen=True)
class WakeDecision:
    action: str
    query: str = ""
    bypassed: bool = False  # accepted via hotkey / active window rather than wake word


class WakeGate:
    """Decides what to do with each recognized utterance."""

    def __init__(self, require_wake_word: bool = True,
                 clock: Callable[[], float] = time.monotonic):
        self.require_wake_word = require_wake_word
        self._clock = clock
        self._lock = threading.Lock()
        self._direct_until = 0.0
        self._active_until = 0.0

    def arm_direct(self, window: float = DIRECT_WINDOW_S) -> None:
        """Alt+R: the next utterance bypasses the wake word."""
        with self._lock:
            self._direct_until = self._clock() + window

    def open_active_window(self, window: float = ACTIVE_WINDOW_S) -> None:
        with self._lock:
            self._active_until = self._clock() + window

    def needs_wake_word(self) -> bool:
        """True while speech counts only if it starts with the wake word. Unlike evaluate, this uses nothing up."""
        with self._lock:
            return self.require_wake_word and self._clock() > max(self._direct_until, self._active_until)

    def _consume_bypass(self) -> bool:
        now = self._clock()
        with self._lock:
            armed = now <= self._direct_until or now <= self._active_until
            self._direct_until = self._active_until = 0.0
            return armed

    def evaluate(self, text: str) -> WakeDecision:
        text = (text or "").strip()
        if not text:
            return WakeDecision(ACTION_IGNORE)
        if not self.require_wake_word:
            has_wake, rest = strip_wake_word(text)
            if has_wake and not rest:
                return WakeDecision(ACTION_ACK)
            return WakeDecision(ACTION_RUN, rest if has_wake else text)

        has_wake, rest = strip_wake_word(text)
        if has_wake:
            with self._lock:  # an explicit wake word supersedes any pending bypass
                self._direct_until = self._active_until = 0.0
            if rest:
                return WakeDecision(ACTION_RUN, rest)
            self.open_active_window()
            return WakeDecision(ACTION_ACK)
        if self._consume_bypass():
            return WakeDecision(ACTION_RUN, text, bypassed=True)
        return WakeDecision(ACTION_IGNORE)
