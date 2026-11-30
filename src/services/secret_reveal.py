"""One-shot, in-memory hand-off of a secret to the local HUD (never written to disk, never sent to the model)."""
import threading
import time
from typing import Optional

_lock = threading.Lock()
_pending: Optional[dict] = None
TTL_SECONDS = 60


def offer(label: str, secret: str) -> None:
    global _pending
    with _lock:
        _pending = {"label": label, "secret": secret, "expires": time.monotonic() + TTL_SECONDS}


def take() -> Optional[dict]:
    """Return {"label", "secret"} once, then forget it."""
    global _pending
    with _lock:
        item, _pending = _pending, None
    if item and item["expires"] > time.monotonic():
        return {"label": item["label"], "secret": item["secret"]}
    return None
