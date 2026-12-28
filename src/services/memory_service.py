"""Full conversation archive (``conversations_archive.jsonl``), read only on demand.

Every completed turn is appended as one JSON line (timestamp, role, text). The archive is never
injected into prompts; only ``search_conversation_archive`` and the HUD's ``/history`` read it. At MAX_ARCHIVE_BYTES the file
becomes ``.jsonl.1``, replacing the previous one, so at most two files of that size exist.
"""
import json
import os
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

from src.config.log import get_logger, redact_secrets
from src.config.paths import runtime_file

logger = get_logger(__name__)

ARCHIVE_FILENAME = "conversations_archive.jsonl"
MAX_ARCHIVE_BYTES = 5_000_000
_lock = threading.Lock()


def _path(path: Optional[Path]) -> Path:
    return Path(path) if path is not None else runtime_file(ARCHIVE_FILENAME)


def _older(path: Path) -> Path:
    return path.with_name(path.name + ".1")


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
            try:
                if p.exists() and p.stat().st_size >= MAX_ARCHIVE_BYTES:
                    os.replace(p, _older(p))
            except OSError as err:  # in use: keep appending, the next turn tries again
                logger.warning("Could not rotate the conversation archive: %s", type(err).__name__)
            with p.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError as err:
            logger.warning("Could not append to conversation archive: %s", err)


def clear(path: Optional[Path] = None) -> bool:
    """Delete the archive and its older copy ("forget everything"). False when a file could not be deleted."""
    p, done = _path(path), True
    with _lock:
        for f in (p, _older(p)):
            try:
                f.unlink(missing_ok=True)
            except OSError as err:
                logger.warning("Could not delete %s: %s", f.name, type(err).__name__)
                done = False
    return done


def search(query: str, limit: int = 10, path: Optional[Path] = None) -> List[Dict[str, str]]:
    """Newest-first turns containing every word of ``query`` (case-insensitive)."""
    return recent(query, limit=limit, path=path) if query.split() else []


def recent(query: str = "", since: str = "", limit: int = 50, path: Optional[Path] = None) -> List[Dict[str, str]]:
    """Newest-first turns from ``since`` ("YYYY-MM-DD", empty = all) on, filtered like ``search`` when ``query`` is given."""
    words = query.lower().split()
    hits: List[Dict[str, str]] = []
    lines: List[str] = []
    with _lock:
        for p in (_older(_path(path)), _path(path)):  # oldest first
            try:
                with p.open(encoding="utf-8") as f:
                    lines += f.readlines()
            except FileNotFoundError:
                continue
            except OSError as err:
                logger.warning("Could not read conversation archive: %s", err)
    for raw in reversed(lines):  # shortcut: linear scan of at most 2 x MAX_ARCHIVE_BYTES, use an index if that cap grows
        try:
            turn = json.loads(raw)
        except ValueError:
            continue
        if str(turn.get("ts", "")) < since:
            break  # turns are stored in time order
        text = str(turn.get("text", ""))
        if all(w in text.lower() for w in words):
            hits.append({"ts": turn.get("ts", ""), "role": turn.get("role", ""), "text": text[:500]})
            if len(hits) >= limit:
                break
    return hits
