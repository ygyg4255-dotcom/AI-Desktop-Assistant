"""Shadow-mode turn complexity classifier: pure, deterministic, zero-LLM. Logged only, never acted on."""
import re
from typing import Sequence

HISTORY_DEPTH_L3 = 16  # live memory window is 20 messages; beyond 16 the thread is long
_CODE_PACKS = frozenset({"dev_coding"})
_URL_RE = re.compile(r"https?://|\bwww\.", re.IGNORECASE)
_RESEARCH_RE = re.compile(
    r"\b(?:search(?:\s+for)?|look\s*up|compare|analy[sz]e|research|investigate)\b|ابحث|بحث|قارن|حلل|حلّل",
    re.IGNORECASE)


def classify_turn(message: str, *, local_intent_hit: bool = False, tainted_resume: bool = False,
                  compound: bool = False, active_packs: Sequence[str] = (),
                  has_attachments_or_urls: bool = False, history_depth: int = 0) -> str:
    """Return "L1" (local intent), "L3" (heavy) or "L2" (default).

    ``tainted_resume`` is accepted for the caller's signature but does not change the level yet.
    """
    if local_intent_hit:
        return "L1"
    packs = set(active_packs or ())
    if (compound or len(packs) >= 2 or packs & _CODE_PACKS or has_attachments_or_urls
            or _URL_RE.search(message or "") or _RESEARCH_RE.search(message or "")
            or history_depth > HISTORY_DEPTH_L3):
        return "L3"
    return "L2"
