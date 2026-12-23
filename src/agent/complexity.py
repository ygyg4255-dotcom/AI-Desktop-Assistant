"""Turn complexity classifier: pure, deterministic, zero-LLM. The level is logged and, when ALTRON_AUTO_ROUTE is on,
picks the model (AgentExecutor._pick_model)."""
import re
from typing import NamedTuple, Sequence

from src.agent.memory import ACTIVE_WINDOW

_CODE_PACKS = frozenset({"dev_coding"})
_URL_RE = re.compile(r"https?://|\bwww\.", re.IGNORECASE)
_RESEARCH_RE = re.compile(
    r"\b(?:search(?:\s+for)?|look\s*up|compare|analy[sz]e|research|investigate)\b|ابحث|بحث|قارن|(?<!م)حلّ?ل",
    re.IGNORECASE)


class TurnDecision(NamedTuple):
    level: str   # "L1" (local, no API call), "L2" (default) or "L3" (heavy)
    reason: str  # fixed code of the first rule that matched; never contains message text


def decide_turn(message: str, *, local_intent_hit: bool = False, tainted_resume: bool = False,
                compound: bool = False, active_packs: Sequence[str] = (),
                has_attachments_or_urls: bool = False, history_depth: int = 0) -> TurnDecision:
    """Return the level and why. The first matching rule wins.

    ``history_depth`` is the number of messages in the session, not the live window (capped at ACTIVE_WINDOW).
    """
    if tainted_resume:  # fail-safe: work resumed after untrusted content is never downgraded, not even to L1
        return TurnDecision("L3", "tainted_resume")
    if local_intent_hit:
        return TurnDecision("L1", "local_intent")
    packs = set(active_packs or ())
    if compound:
        return TurnDecision("L3", "compound")
    if len(packs) >= 2:
        return TurnDecision("L3", "multi_pack")
    if packs & _CODE_PACKS:
        return TurnDecision("L3", "code_pack")
    if has_attachments_or_urls or _URL_RE.search(message or ""):
        return TurnDecision("L3", "url_or_attachment")
    if _RESEARCH_RE.search(message or ""):
        return TurnDecision("L3", "research")
    if history_depth > ACTIVE_WINDOW:  # a full window is a normal chat; beyond it, older turns are only a summary
        return TurnDecision("L3", "deep_history")
    return TurnDecision("L2", "default")


def classify_turn(message: str, **signals) -> str:
    """Level only; takes the same signals as :func:`decide_turn`."""
    return decide_turn(message, **signals).level
