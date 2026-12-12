"""Lightweight habit tracker: ``habits.json`` in the runtime dir. Read only when a tool asks."""
import json
import os
import threading
import time
from typing import Any, Dict, List

from src.config.log import get_logger, redact_secrets
from src.config.paths import runtime_file

logger = get_logger(__name__)

HABITS_FILENAME = "habits.json"
MAX_HABITS = 200
_lock = threading.Lock()


def _part_of_day() -> str:
    h = time.localtime().tm_hour
    return "morning" if 5 <= h < 12 else "afternoon" if 12 <= h < 17 else "evening" if 17 <= h < 22 else "night"


def _load() -> List[Dict[str, Any]]:
    try:
        data = json.loads(runtime_file(HABITS_FILENAME).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as err:
        logger.warning("Ignoring unreadable habits file: %s", err)
        return []
    return [h for h in data if isinstance(h, dict) and h.get("habit")] if isinstance(data, list) else []


def log_habit(habit: str, kind: str = "routine") -> Dict[str, Any]:
    """Record one occurrence of a habit; repeats bump the count and the time-of-day tally."""
    habit = redact_secrets(" ".join(habit.split()))[:200]
    part = _part_of_day()
    with _lock:
        habits = _load()
        entry = next((h for h in habits if h["habit"].lower() == habit.lower()), None)
        if entry is None:
            entry = {"habit": habit, "kind": kind, "count": 0, "times": {}}
            habits.append(entry)
        entry["count"] += 1
        entry["times"][part] = entry["times"].get(part, 0) + 1
        entry["last"] = time.strftime("%Y-%m-%d %H:%M")
        habits = sorted(habits, key=lambda h: h.get("last", ""))[-MAX_HABITS:]
        path = runtime_file(HABITS_FILENAME)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(habits, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    return entry


def get_habits(limit: int = 20) -> List[Dict[str, Any]]:
    """Most frequent first."""
    with _lock:
        return sorted(_load(), key=lambda h: h.get("count", 0), reverse=True)[:limit]
