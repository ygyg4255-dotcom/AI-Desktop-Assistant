"""Recipes: named lists of tool calls that worked once, in ``recipes.json``.

Nothing here runs a step. ``recipe run`` hands the steps back to the model, whose calls pass the normal permission gates.
"""
import copy
import json
import os
import threading
from typing import Any, Dict, Iterator, List

from src.config.paths import runtime_file
from src.services.routines import _NAME
from src.storage.state_files import read_json_state

RECIPES_FILENAME = "recipes.json"
MAX_RECIPES = 20
MAX_STEPS = 10
MAX_CHARS = 6000  # of all steps as JSON: the owner has to be able to read them on the approval card
_POINTER_TOOLS = frozenset({"gui_click", "gui_scroll"})  # they act on whatever is at that place then
_lock = threading.Lock()


class RecipeError(ValueError):
    """The recipe cannot be saved or used; the message is safe to show the user and names no value."""


def clean_name(name: Any) -> str:
    name = " ".join(str(name or "").split())
    if not _NAME.match(name):
        raise RecipeError("The recipe's name must be 1-40 letters, digits, spaces, dots, dashes or underscores.")
    return name


def _texts(value: Any, key: str = "") -> Iterator[str]:
    """Every value with the name of its field, because "hunter2" is only a secret next to "password"."""
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _texts(v, str(k))
    elif isinstance(value, list):
        for v in value:
            yield from _texts(v, key)
    elif value not in (None, "", False):
        yield f"{key}: {value}"


def check_steps(steps: Any) -> List[Dict[str, Any]]:
    """The steps as they may be saved and handed back. Raises RecipeError."""
    from src.agent.memory_store import looks_secret  # lazy: src.agent imports services
    if not isinstance(steps, list) or not steps:
        raise RecipeError("There is nothing to save: no action of a recent request worked. Do the task first, then save it.")
    if len(steps) > MAX_STEPS:
        raise RecipeError(f"Refused: the last task took {len(steps)} actions and a recipe can have at most {MAX_STEPS}.")
    out = []
    for n, step in enumerate(steps, 1):
        tool, args = (step.get("tool"), step.get("args")) if isinstance(step, dict) else (None, None)
        if not isinstance(tool, str) or not tool or not isinstance(args, dict):
            raise RecipeError(f"Refused: step {n} is damaged.")
        if tool in _POINTER_TOOLS:
            raise RecipeError(f"Refused: step {n} ({tool}) acts on a place on the screen, where something else can be next time.")
        if any(map(looks_secret, _texts(args))):
            raise RecipeError(f"Refused: step {n} ({tool}) looks like it contains a secret (a password, PIN, key or token).")
        out.append({"tool": tool, "args": copy.deepcopy(args)})
    if len(json.dumps(out, ensure_ascii=False)) > MAX_CHARS:
        raise RecipeError(f"Refused: the steps are too long to save (more than {MAX_CHARS} characters).")
    return out


def _load() -> Dict[str, Any]:
    return read_json_state(runtime_file(RECIPES_FILENAME), dict)


def _save(saved: Dict[str, Any]) -> None:
    path = runtime_file(RECIPES_FILENAME)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _find(saved: Dict[str, Any], name: Any) -> str:
    key = " ".join(str(name or "").split()).lower()
    return next((k for k in saved if k.lower() == key), "")


def _check_free(saved: Dict[str, Any], name: str) -> None:
    if _find(saved, name):
        raise RecipeError(f"A recipe called '{name}' already exists. Delete it first or use another name.")
    if len(saved) >= MAX_RECIPES:
        raise RecipeError(f"At most {MAX_RECIPES} recipes can be saved; delete one first.")


def check_new(name: Any, steps: Any) -> List[Dict[str, Any]]:
    """What ``save`` checks, before the owner is asked: the steps, or RecipeError."""
    name, steps = clean_name(name), check_steps(steps)
    with _lock:
        _check_free(_load(), name)
    return steps


def save(name: Any, steps: Any) -> str:
    name, steps = clean_name(name), check_steps(steps)
    with _lock:
        saved = _load()
        _check_free(saved, name)
        _save({**saved, name: steps})
    return name


def list_recipes() -> Dict[str, Any]:
    """name -> steps, as they are in the file: an entry damaged by hand is listed too, so that it can be deleted."""
    with _lock:
        return _load()


def steps_of(name: Any) -> List[Dict[str, Any]]:
    saved = list_recipes()
    found = _find(saved, name)
    if not found:
        raise RecipeError("No recipe with that name.")
    return check_steps(saved[found])


def delete(name: Any) -> bool:
    with _lock:
        saved = _load()
        found = _find(saved, name)
        if found:
            del saved[found]
            _save(saved)
        return bool(found)
