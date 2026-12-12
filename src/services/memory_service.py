"""Full conversation archive (``conversations_archive.jsonl``), read only on demand.

Every completed turn is appended as one JSON line (timestamp, role, text). The archive is never
injected into prompts; ``search_conversation_archive`` is the only reader.
"""
import json
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

from src.config.log import get_logger, redact_secrets
from src.config.paths import runtime_file

logger = get_logger(__name__)

ARCHIVE_FILENAME = "conversations_archive.jsonl"
_lock = threading.Lock()


def _path(path: Optional[Path]) -> Path:
    return Path(path) if path is not None else runtime_file(ARCHIVE_FILENAME)


def append_turn(role: str, text: str, path: Optional[Path] = None) -> None:
    """Append one turn (redacted). Best-effort: never raises."""
    if role not in ("user", "assistant") or not text or not text.strip():
        return
    line = json.dumps({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "role": role,
                       "text": redact_secrets(text.strip())}, ensure_ascii=False)
    with _lock:
        try:
            p = _path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError as err:
            logger.warning("Could not append to conversation archive: %s", err)


def search(query: str, limit: int = 10, path: Optional[Path] = None) -> List[Dict[str, str]]:
    """Newest-first turns containing every word of ``query`` (case-insensitive)."""
    words = query.lower().split()
    if not words:
        return []
    hits: List[Dict[str, str]] = []
    try:
        with _lock, _path(path).open(encoding="utf-8") as f:
            lines = f.readlines()
    except FileNotFoundError:
        return []
    except OSError as err:
        logger.warning("Could not read conversation archive: %s", err)
        return []
    for raw in reversed(lines):  # shortcut: linear scan, upgrade to an index if the file gets huge
        try:
            turn = json.loads(raw)
        except ValueError:
            continue
        text = str(turn.get("text", ""))
        if all(w in text.lower() for w in words):
            hits.append({"ts": turn.get("ts", ""), "role": turn.get("role", ""), "text": text[:500]})
            if len(hits) >= limit:
                break
    return hits
