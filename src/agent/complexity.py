"""Turn complexity classifier: pure, deterministic, zero-LLM. The level is logged and, when ALTRON_AUTO_ROUTE is on,
picks the model (AgentExecutor._pick_model)."""
import re
from typing import Sequence

_CODE_PACKS = frozenset({"dev_coding"})
_URL_RE = re.compile(r"https?://|\bwww\.", re.IGNORECASE)
_RESEARCH_RE = re.compile(
    r"\b(?:search(?:\s+for)?|look\s*up|compare|analy[sz]e|research|investigate)\b|ابحث|بحث|قارن|(?<!م)حلّ?ل",
    re.IGNORECASE)


def classify_turn(message: str, *, local_intent_hit: bool = False, tainted_resume: bool = False,
                  compound: bool = False, active_packs: Sequence[str] = (),
                  has_attachments_or_urls: bool = False, history_depth: int = 0) -> str:
    """Return "L1" (local intent), "L3" (heavy) or "L2" (default).

    ``tainted_resume`` and ``history_depth`` are accepted for the caller's signature but does not change the level yet.
    """
    if local_intent_hit:
        return "L1"
    packs = set(active_packs or ())
    if (compound or len(packs) >= 2 or packs & _CODE_PACKS or has_attachments_or_urls
            or _URL_RE.search(message or "") or _RESEARCH_RE.search(message or "")):
        return "L3"
    return "L2"
