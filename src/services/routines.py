"""Workspace routines: named lists of structured, safe launch steps in ``routines.json``.

Only ``open_app`` / ``open_folder`` / ``open_url`` exist: there is no step that carries a shell
command. This module checks structure and caps only; the tool layer injects ``launchers`` that
apply the security checks (app approval rules, sensitive paths, URL validation) at save AND run time.
"""
import json
import os
import re
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.config.log import get_logger
from src.config.paths import runtime_file
from src.storage.state_files import read_json_state

logger = get_logger(__name__)

ROUTINES_FILENAME = "routines.json"
MAX_ROUTINES = 20
MAX_STEPS_PER_ROUTINE = 10
MAX_FIELD_CHARS = 500
STEP_TYPES = {"open_app": "app", "open_folder": "path", "open_url": "url"}  # type -> its one required field
_NAME = re.compile(r"^[\w][\w .\-]{0,39}$")
_lock = threading.Lock()


class RoutineError(ValueError):
    """Bad routine name/steps or a store limit; the message is safe to show the user."""


def clean_name(name: Any) -> str:
    name = " ".join(str(name or "").split())
    if not _NAME.match(name):
        raise RoutineError("Routine name must be 1-40 letters, digits, spaces, dots, dashes or underscores.")
    return name


def clean_steps(steps: Any) -> List[Dict[str, Any]]:
    if not isinstance(steps, list) or not steps:
        raise RoutineError("A routine needs a non-empty list of steps.")
    if len(steps) > MAX_STEPS_PER_ROUTINE:
        raise RoutineError(f"A routine can have at most {MAX_STEPS_PER_ROUTINE} steps.")
    out = []
    for i, step in enumerate(steps, 1):
        kind = step.get("type") if isinstance(step, dict) else None
        if kind not in STEP_TYPES:
            raise RoutineError(f"Step {i}: type must be one of {', '.join(STEP_TYPES)}.")
        field = STEP_TYPES[kind]
        value = step.get(field)
        if not isinstance(value, str) or not value.strip() or len(value) > MAX_FIELD_CHARS \
                or any(ord(c) < 32 for c in value):
            raise RoutineError(f"Step {i}: '{field}' must be a short single-line text.")
        clean = {"type": kind, field: value.strip()}
        if kind == "open_folder" and step.get("in_editor") is True:
            clean["in_editor"] = True
        out.append(clean)  # unknown keys are dropped, so nothing else can ride along
    return out


def _load() -> Dict[str, List[Dict[str, Any]]]:
    return read_json_state(runtime_file(ROUTINES_FILENAME), dict)


def _save(routines: Dict[str, List[Dict[str, Any]]]) -> None:
    path = runtime_file(ROUTINES_FILENAME)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(routines, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def save_routine(name: Any, steps: Any) -> Tuple[str, List[Dict[str, Any]]]:
    name, steps = clean_name(name), clean_steps(steps)
    with _lock:
        routines = _load()
        existing = next((k for k in routines if k.lower() == name.lower()), None)
        if existing is None and len(routines) >= MAX_ROUTINES:
            raise RoutineError(f"At most {MAX_ROUTINES} routines can be saved; delete one first.")
        routines.pop(existing, None)
        routines[name] = steps
        _save(routines)
    return name, steps


def list_routines() -> Dict[str, List[Dict[str, Any]]]:
    with _lock:
        return _load()


def get_routine(name: Any) -> Optional[Tuple[str, List[Dict[str, Any]]]]:
    key = " ".join(str(name or "").split()).lower()
    with _lock:
        for k, v in _load().items():
            if k.lower() == key:
                return k, v
    return None


def rename_routine(old: str, new: Any) -> bool:
    """False when there is no routine called ``old``; a name that is taken or not allowed raises RoutineError."""
    new = clean_name(new)
    with _lock:
        routines = _load()
        if old not in routines:
            return False
        if any(k != old and k.lower() == new.lower() for k in routines):
            raise RoutineError("Another routine already has that name.")
        _save({new if k == old else k: v for k, v in routines.items()})
        return True


def delete_routine(name: Any) -> bool:
    key = " ".join(str(name or "").split()).lower()
    with _lock:
        routines = _load()
        found = next((k for k in routines if k.lower() == key), None)
        if found is None:
            return False
        del routines[found]
        _save(routines)
        return True


def run_steps(steps: List[Dict[str, Any]], launchers: Dict[str, Callable[[Dict[str, Any]], Optional[str]]]) -> Dict[str, Any]:
    """Run every step in order; a failing step is recorded and the rest still run.

    A launcher returns None on success or an error string; an exception counts as a failure."""
    opened, failed = [], []
    for step in clean_steps(steps):  # re-validated: the file on disk is not trusted
        label = f"{step['type']}: {step[STEP_TYPES[step['type']]]}"
        try:
            err = launchers[step["type"]](step)
        except Exception as exc:
            logger.debug("routine step %s raised: %s", label, exc)
            err = "could not be launched"
        (failed.append({"step": label, "error": err}) if err else opened.append(label))
    return {"opened": opened, "failed": failed,
            "summary": f"Opened {len(opened)} step(s)" + (f", {len(failed)} failed." if failed else ".")}
