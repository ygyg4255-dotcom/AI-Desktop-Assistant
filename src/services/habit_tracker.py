"""Lightweight habit tracker: ``habits.json`` in the runtime dir. Read only when a tool asks."""
import json
import os
import threading
import time
from typing import Any, Dict, List

from src.config.log import redact_secrets
from src.config.paths import runtime_file
from src.storage.state_files import delete_state, read_json_state

HABITS_FILENAME = "habits.json"
MAX_HABITS = 200
MAX_HABIT_CHARS = 200
_lock = threading.Lock()


def _part_of_day() -> str:
    h = time.localtime().tm_hour
    return "morning" if 5 <= h < 12 else "afternoon" if 12 <= h < 17 else "evening" if 17 <= h < 22 else "night"


def _load() -> List[Dict[str, Any]]:
    return [h for h in read_json_state(runtime_file(HABITS_FILENAME), list) if isinstance(h, dict) and h.get("habit")]


def _save(habits: List[Dict[str, Any]]) -> None:
    path = runtime_file(HABITS_FILENAME)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(habits, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def log_habit(habit: str, kind: str = "routine") -> Dict[str, Any]:
    """Record one occurrence of a habit; repeats bump the count and the time-of-day tally."""
    habit = redact_secrets(" ".join(habit.split()))[:MAX_HABIT_CHARS]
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
        _save(sorted(habits, key=lambda h: h.get("last", ""))[-MAX_HABITS:])
    return entry


def change_habit(old: str, new: str = "") -> bool:
    """Reword one habit (its counts stay), or delete it when ``new`` is empty. False when it is not there."""
    if len(new) > MAX_HABIT_CHARS:
        raise ValueError(f"A habit can have at most {MAX_HABIT_CHARS} characters.")
    with _lock:
        habits = _load()
        entry = next((h for h in habits if h["habit"] == old), None)
        if entry is None:
            return False
        if not new:
            habits.remove(entry)
        elif any(h is not entry and h["habit"].lower() == new.lower() for h in habits):
            raise ValueError("That habit is already in the list.")
        else:
            entry["habit"] = redact_secrets(new)
        _save(habits)
    return True


def clear() -> bool:
    with _lock:
        return delete_state(runtime_file(HABITS_FILENAME))


def get_habits(limit: int = 20) -> List[Dict[str, Any]]:
    """Most frequent first."""
    with _lock:
        return sorted(_load(), key=lambda h: h.get("count", 0), reverse=True)[:limit]
