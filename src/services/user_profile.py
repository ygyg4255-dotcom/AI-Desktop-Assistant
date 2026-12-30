"""Compact permanent user profile (``profile.md``): read into the cached system prompt, written only on request."""
import os
import threading
from typing import List

from src.config.log import get_logger, redact_secrets
from src.config.paths import runtime_file
from src.storage.state_files import delete_state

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
        _check_size(new)
        _write(new)
    return new


def shown_lines() -> List[str]:
    """The profile line by line for the HUD. The file can be edited by hand, so secrets are hidden here too."""
    return [_shown(line) for line in read_profile().split("\n") if line.strip()]


def change_line(old: str, new: str = "") -> bool:
    """Replace the line shown as ``old``, or delete it when ``new`` is empty. False when it is not there.

    Raises OSError when the file cannot be read, so it is never saved over, and ValueError past the size limit."""
    with _lock:
        try:
            lines = runtime_file(PROFILE_FILENAME).read_text(encoding="utf-8").split("\n")
        except FileNotFoundError:
            return False
        at = next((i for i, line in enumerate(lines) if _shown(line) == old), None)
        if at is None:
            return False
        lines[at:at + 1] = [new] if new else []
        text = "\n".join(lines)
        if new:
            _check_size(text)
        _write(text)
    return True


def clear() -> bool:
    with _lock:
        return delete_state(runtime_file(PROFILE_FILENAME))


def _shown(line: str) -> str:
    return redact_secrets(line.strip())


def _check_size(text: str) -> None:
    if len(text) > MAX_PROFILE_CHARS:
        raise ValueError(f"Profile would be {len(text)} chars; the limit is {MAX_PROFILE_CHARS}. "
                         "Shorten it or replace the profile with a condensed version.")


def _write(text: str) -> None:
    path = runtime_file(PROFILE_FILENAME)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
