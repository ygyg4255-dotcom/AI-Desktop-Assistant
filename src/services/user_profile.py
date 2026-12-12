"""Compact permanent user profile (``profile.md``): read into the cached system prompt, written only on request."""
import os
import threading

from src.config.log import get_logger
from src.config.paths import runtime_file

logger = get_logger(__name__)

PROFILE_FILENAME = "profile.md"
MAX_PROFILE_CHARS = 1500
_lock = threading.Lock()


def read_profile() -> str:
    try:
        return runtime_file(PROFILE_FILENAME).read_text(encoding="utf-8").strip()[:MAX_PROFILE_CHARS]
    except FileNotFoundError:
        return ""
    except OSError as err:
        logger.warning("Ignoring unreadable profile: %s", err)
        return ""


def update_profile(text: str, replace: bool = False) -> str:
    """Append a line (or replace the whole profile). Raises ValueError if it would pass the cap."""
    text = text.strip()
    with _lock:
        new = text if replace else "\n".join(p for p in (read_profile(), text) if p)
        if len(new) > MAX_PROFILE_CHARS:
            raise ValueError(f"Profile would be {len(new)} chars; the limit is {MAX_PROFILE_CHARS}. "
                             "Shorten it or replace the profile with a condensed version.")
        path = runtime_file(PROFILE_FILENAME)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(new, encoding="utf-8")
        os.replace(tmp, path)
    return new
