"""Reading runtime state files without losing data: corrupt ones are kept aside, locked ones are left alone."""
import json
import os
import time
from pathlib import Path
from typing import Any

from src.config.log import get_logger

logger = get_logger(__name__)


def move_aside(path: Path, reason: str) -> None:
    """Keep a corrupt file as ``<name>.corrupt-<epoch>``. Raises OSError if it cannot be moved."""
    aside = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
    os.replace(path, aside)
    logger.warning("%s was unreadable, corrupt (%s); moved aside to %s", path.name, reason, aside.name)


def delete_state(path: Path) -> bool:
    """Delete a state file and its kept corrupt copies, which hold the same private data. False when one could not be deleted."""
    done = True
    for f in (path, *path.parent.glob(f"{path.name}.corrupt-*")):
        try:
            f.unlink(missing_ok=True)
        except OSError as err:
            logger.warning("Could not delete %s: %s", f.name, type(err).__name__)
            done = False
    return done


def read_json_state(path: Path, kind: type) -> Any:
    """Parsed JSON of type ``kind``; empty when the file is missing or was corrupt (then moved aside).

    A file that is locked or cannot be moved raises OSError, so the caller never saves over data it did not read.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return kind()
    except ValueError as err:  # bad JSON or bad UTF-8
        reason = type(err).__name__
    else:
        if isinstance(data, kind):
            return data
        reason = f"expected a {kind.__name__}"
    move_aside(path, reason)
    return kind()
