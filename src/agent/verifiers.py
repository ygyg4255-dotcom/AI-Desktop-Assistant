"""Zero-cost post-execution verifiers: check the real state after a tool reports success.

A verifier gets (tool_input, result) and returns a failure detail string, or None when the
check passes or cannot be made. ``verify_result`` never raises.
"""
import shutil
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from src.agent.tools.apps import APP_URI_MAP, _process_name
from src.agent.tools.base import ToolResult
from src.agent.tools.files import resolve_user_path
from src.config.log import get_logger

logger = get_logger(__name__)

_READ_TRIES = 4  # a sync client or antivirus can hold a new file for a moment


def _file_write(inp: Dict[str, Any], res: ToolResult) -> Optional[str]:
    path = resolve_user_path(inp.get("path", ""))
    if not path.exists():
        return f"Verification failed: {path} does not exist after the write."
    if not path.is_file():
        return f"Verification failed: {path} is not a file."
    if not isinstance(inp.get("content"), str):
        return None
    want = inp["content"].encode("utf-8")
    for attempt in range(1, _READ_TRIES + 1):
        try:
            got = path.read_bytes()
            break
        except OSError as err:
            logger.debug("read-back %d/%d of %s failed: %s", attempt, _READ_TRIES, path, err)
            if attempt == _READ_TRIES:  # not None: the executor would report the write as verified
                return f"Verification failed: {path} exists but could not be read back to check its content."
            time.sleep(0.25)
    if got == want:
        return None
    if want.startswith(got):
        return f"Verification failed: partial write, {len(got)} of {len(want)} bytes are in {path}."
    return f"Verification failed: the contents of {path} do not match what was written."


def _file_move(inp: Dict[str, Any], res: ToolResult) -> Optional[str]:
    src, dst = resolve_user_path(inp.get("source", "")), resolve_user_path(inp.get("destination", ""))
    told = res.output.get("final_path") if isinstance(res.output, dict) else None
    final = Path(told) if told else (dst / src.name if dst.is_dir() else dst)
    if final == src:
        return None
    if not final.exists():
        return f"Verification failed: {final} does not exist after the move."
    if src.exists():
        return f"Verification failed: partial move, {final} exists but {src} still exists after the move."
    return None


def _file_delete(inp: Dict[str, Any], res: ToolResult) -> Optional[str]:
    path = resolve_user_path(inp.get("path", ""))
    return f"Verification failed: {path} still exists after the delete." if path.exists() else None


def _app_open(inp: Dict[str, Any], res: ToolResult) -> Optional[str]:
    # shortcut: only apps launched from a PATH executable are checked (Store/URI apps have no
    # predictable process name); upgrade to a window-title check if those matter.
    name = str(inp.get("app_name") or "").strip()
    exe = shutil.which(name) if name and name.lower() not in APP_URI_MAP else None
    if not exe:
        return None
    import psutil
    stem = Path(exe).stem.lower()
    deadline = time.time() + 2.0
    while True:
        if any(stem in (p.info["name"] or "").lower() for p in psutil.process_iter(["name"])):
            return None
        if time.time() >= deadline:
            return f"Verification failed: no running process for '{name}' after launch."
        time.sleep(0.25)


def _app_close(inp: Dict[str, Any], res: ToolResult) -> Optional[str]:
    import psutil
    pid, name = inp.get("pid"), str(inp.get("app_name") or "").strip()
    if not pid and not name:
        return None
    exe = _process_name(name) if name else ""
    deadline = time.time() + 1.5
    while True:
        running = psutil.pid_exists(int(pid)) if pid else any(
            (p.info["name"] or "").lower() == exe for p in psutil.process_iter(["name"]))
        if not running:
            return None
        if time.time() >= deadline:
            closed = res.output.get("count") if isinstance(res.output, dict) else 0
            partial = f"partial close, {closed} process(es) closed but " if closed and not pid else ""
            return f"Verification failed: {partial}'{pid or name}' is still running after close."
        time.sleep(0.25)


def _volume(inp: Dict[str, Any], res: ToolResult) -> Optional[str]:
    # Readback needs pycaw; without it (or on any API mismatch) the check is skipped, not failed.
    if str(inp.get("action")) != "set_volume":
        return None
    try:
        from pycaw.pycaw import AudioUtilities
        level = round(AudioUtilities.GetSpeakers().EndpointVolume.GetMasterVolumeLevelScalar() * 100)
    except Exception as err:
        logger.debug("volume readback unavailable: %s", err)
        return None
    want = int(res.output.get("volume", -1)) if isinstance(res.output, dict) else -1
    return None if abs(level - want) <= 4 else f"Verification failed: volume reads {level}%, expected {want}%."


VERIFIERS: Dict[str, Callable[[Dict[str, Any], ToolResult], Optional[str]]] = {
    "file_write": _file_write,
    "file_move": _file_move,
    "file_delete": _file_delete,
    "app_open": _app_open,
    "app_close": _app_close,
    "system_control": _volume,
}


def verify_result(tool_name: str, tool_input: Dict[str, Any], result: ToolResult) -> Optional[str]:
    check = VERIFIERS.get(tool_name)
    if check is None:
        return None
    try:
        return check(tool_input, result)
    except Exception as err:
        logger.debug("verifier for %s errored: %s", tool_name, err)
        return None
