"""Thread-safe state helper for Ultron HUD web interface with live hardware metrics."""
import itertools
import json
import os
import threading
import time
from pathlib import Path
from typing import Optional, Dict, Any, List

import psutil

from src.config.log import get_logger, redact_secrets
from src.config.paths import runtime_file

logger = get_logger(__name__)

STATUS_FILE = runtime_file("status.json")
_LOCK = threading.Lock()
_METRICS_LOCK = threading.Lock()

# Authoritative HUD state lives in memory; status.json is only a flushed snapshot.
_STATE: Dict[str, Any] = {"state": "Idle", "updated_at": time.time(), "logs": []}
_MAX_LOGS = 50
_MAX_MESSAGES = 10  # shortcut: the island polls every 250 ms, so more than this many in between would be missed
_MESSAGE_IDS = itertools.count(1)  # never reused: the chat feed merges repeated lines and can be cleared

_METRICS_CACHE: Dict[str, Any] = {}
_LAST_METRICS_FETCH: float = 0.0
_WARNED: set = set()
_LAST_CPU: Optional[tuple] = None  # (busy seconds, total seconds) of the previous reading
_LAST_NET: Optional[tuple] = None  # (monotonic time, bytes sent, bytes received) of the previous reading
_PDH: Optional[tuple] = None  # (query, GPU counter, thermal counter); () when Windows has no such counters
_THINKING_SINCE: Optional[float] = None
_MIC_LEVEL: tuple = (0.0, 0.0)  # (RMS 0..1, monotonic time)


def _warn_once(key: str, msg: str, *args: Any) -> None:
    """WARNING the first time a recurring failure happens, DEBUG afterwards (no log spam)."""
    if key in _WARNED:
        logger.debug(msg, *args)
    else:
        _WARNED.add(key)
        logger.warning(msg, *args)


def _cpu_percent() -> float:
    """Load since the previous reading. psutil.cpu_percent() keeps its baseline per thread, and every HUD request
    is a new thread, so there it always answered 0."""
    global _LAST_CPU
    times, prev = psutil.cpu_times(), _LAST_CPU
    _LAST_CPU = (sum(times) - times.idle, sum(times))
    if prev is None or _LAST_CPU[1] <= prev[1]:
        return psutil.cpu_percent(interval=0.1)
    return min(100.0, max(0.0, 100 * (_LAST_CPU[0] - prev[0]) / (_LAST_CPU[1] - prev[1])))


def _net_mbps() -> Dict[str, Any]:
    """Up/down speed since the previous reading; None on the first one."""
    global _LAST_NET
    net, now, prev = psutil.net_io_counters(), time.monotonic(), _LAST_NET
    _LAST_NET = (now, net.bytes_sent, net.bytes_recv)
    if prev is None or now <= prev[0]:
        return {"net_up_mbps": None, "net_down_mbps": None}
    up, down = (max(0, b - a) * 8 / 1e6 / (now - prev[0]) for a, b in zip(prev[1:], _LAST_NET[1:]))
    return {"net_up_mbps": round(up, 2), "net_down_mbps": round(down, 2)}


def _windows_sensors() -> Dict[str, Any]:
    """GPU load (busiest engine, like Task Manager) and ACPI thermal zone in °C; None where Windows reports nothing."""
    global _PDH
    out: Dict[str, Any] = {"gpu_percent": None, "cpu_temp": None}
    if _PDH == ():
        return out
    try:
        import win32pdh
        if _PDH is None:
            _PDH = ()  # stays off if any call below fails
            query, counters = win32pdh.OpenQuery(), []
            for path in (r"\GPU Engine(*)\Utilization Percentage", r"\Thermal Zone Information(*)\Temperature"):
                try:
                    counters.append(win32pdh.AddEnglishCounter(query, path))
                except win32pdh.error as err:
                    logger.debug("No counter %s: %s", path, err)
                    counters.append(None)
            _PDH = (query, *counters)
            win32pdh.CollectQueryData(query)  # load is a rate: this reading is only the baseline
    except Exception as err:
        logger.debug("Windows performance counters unavailable: %s", err)
        return out
    query, gpu, thermal = _PDH
    try:
        win32pdh.CollectQueryData(query)
        if thermal:
            kelvin = win32pdh.GetFormattedCounterArray(thermal, win32pdh.PDH_FMT_DOUBLE).values()
            out["cpu_temp"] = round(max(kelvin) - 273.15, 1)
    except Exception as err:
        logger.debug("Thermal zone not readable: %s", err)
    try:
        if gpu:
            engines: Dict[str, float] = {}
            for name, load in win32pdh.GetFormattedCounterArray(gpu, win32pdh.PDH_FMT_DOUBLE).items():
                engine = name.split("_luid_", 1)[-1]  # drop "pid_N": one engine is shared by many processes
                engines[engine] = engines.get(engine, 0.0) + load
            out["gpu_percent"] = round(min(100.0, max(engines.values())), 1)
    except Exception as err:
        logger.debug("GPU load not readable: %s", err)
    return out


def get_system_metrics() -> Dict[str, Any]:
    """Live hardware metrics (see _read_metrics); one reader at a time, the counters are deltas."""
    with _METRICS_LOCK:
        return _read_metrics()


def _read_metrics() -> Dict[str, Any]:
    """Retrieve live CPU, RAM, Disk, and Battery hardware metrics, cached every 2 seconds."""
    global _METRICS_CACHE, _LAST_METRICS_FETCH
    now = time.time()
    if now - _LAST_METRICS_FETCH < 2.0 and _METRICS_CACHE:
        return dict(_METRICS_CACHE)

    try:
        cpu = _cpu_percent()
        ram = psutil.virtual_memory()
        disk = psutil.disk_usage("/")
        batt = psutil.sensors_battery()
        freq = psutil.cpu_freq()

        sensors = _windows_sensors()
        cpu_temp = sensors["cpu_temp"]
        try:
            temps = getattr(psutil, "sensors_temperatures", lambda: {})()
            if temps:
                for name, entries in temps.items():
                    if entries:
                        cpu_temp = entries[0].current
                        break
        except Exception as err:
            logger.debug("CPU temperature unavailable: %s", err)

        _METRICS_CACHE = {
            "cpu_percent": round(cpu, 1),
            "cpu_temp": round(cpu_temp, 1) if cpu_temp is not None else None,  # None = no sensor, never a guess
            "gpu_percent": sensors["gpu_percent"],
            **_net_mbps(),
            "cpu_freq_mhz": round(freq.current, 0) if freq else 0,
            "ram_used_gb": round(ram.used / (1024**3), 1),
            "ram_total_gb": round(ram.total / (1024**3), 1),
            "ram_percent": round(ram.percent, 1),
            "disk_used_gb": round(disk.used / (1024**3), 1),
            "disk_total_gb": round(disk.total / (1024**3), 1),
            "disk_percent": round(disk.percent, 1),
            "battery_percent": round(batt.percent, 0) if batt else 100,
            "battery_plugged": batt.power_plugged if batt else True,
            "net_online": True,
        }
    except Exception as err:
        _warn_once("metrics", "Could not read system metrics: %s", err)

    _LAST_METRICS_FETCH = now
    return dict(_METRICS_CACHE)


def _flush_locked() -> None:
    """Atomically write the in-memory state to status.json. Caller holds _LOCK."""
    tmp = STATUS_FILE.with_name(STATUS_FILE.name + ".tmp")
    try:
        STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(_STATE, ensure_ascii=False, indent=2), encoding="utf-8")
        # A reader (e.g. the HUD's /status.json) can briefly lock the target on Windows.
        for attempt in range(5):
            try:
                os.replace(tmp, STATUS_FILE)
                return
            except PermissionError:
                time.sleep(0.01 * (attempt + 1))
        _warn_once("flush-locked", "status.json is locked; skipped this snapshot")
        tmp.unlink(missing_ok=True)
    except Exception as err:
        _warn_once("flush", "Could not write status.json: %s", err)
        try:
            tmp.unlink(missing_ok=True)
        except OSError as cleanup_err:
            logger.debug("Could not remove %s: %s", tmp.name, cleanup_err)


def get_hud_status() -> Dict[str, Any]:
    """Current HUD status (from memory) enriched with live hardware metrics."""
    with _LOCK:
        data = dict(_STATE)
        data["logs"] = list(_STATE.get("logs", []))
    metrics = get_system_metrics()
    data["metrics"] = metrics
    # Mirror keys at root level for flexible frontend access
    data.update(metrics)
    return data


# Coarse UI state -> operational phase (explicit ``phase=`` wins; "Speaking" is still idle for the HUD).
_PHASE_FROM_STATE = {"idle": "idle", "listening": "listening", "thinking": "thinking", "speaking": "idle"}


def update_hud_status(state: Optional[str] = None, log_entry: Optional[str] = None,
                      phase: Optional[str] = None, channel: Optional[str] = None,
                      pending_approvals: Optional[List[str]] = None, alert: bool = False) -> None:
    """Thread-safe update of HUD state and logs (deduplicating consecutive identical logs).

    For the island: every "Ultron: ..." entry is also a message, ``alert`` marks one that is not a reply (a newer
    reply does not replace it), and ``pending_approvals`` are the questions still open."""
    global _THINKING_SINCE
    with _LOCK:
        # A bare "Ultron: ..." entry can be a reminder toast, so it only counts together with the end of the turn.
        answered = state == "Speaking" or (state == "Idle" and (log_entry or "").startswith("Ultron:"))
        if state == "Thinking" and _THINKING_SINCE is None:
            _THINKING_SINCE = time.monotonic()
        elif _THINKING_SINCE is not None and (answered or state == "Idle"):
            if answered:  # request -> first spoken or written answer
                _STATE["response_s"] = round(time.monotonic() - _THINKING_SINCE, 1)
            _THINKING_SINCE = None
        if state is not None:
            _STATE["state"] = state
            phase = phase or _PHASE_FROM_STATE.get(state.strip().lower())
        if phase:
            _STATE["phase"] = phase
        if pending_approvals is not None:
            _STATE["pending_approvals"] = [redact_secrets(question).strip() for question in pending_approvals]
        if channel:
            _STATE["channel"] = channel

        if log_entry:
            entry = redact_secrets(log_entry).strip()  # status.json and /status must not hold keys/tokens
            if entry:
                logs: List[str] = _STATE.setdefault("logs", [])
                # Never append identical consecutive entries
                if not logs or logs[-1] != entry:
                    logs.append(entry)
                    _STATE["logs"] = logs[-_MAX_LOGS:]
                    _STATE["log_times"] = (_STATE.get("log_times", []) + [time.strftime("%H:%M")])[-_MAX_LOGS:]
            if entry.startswith("Ultron:") and (said := entry[7:].strip()):
                message = {"id": next(_MESSAGE_IDS), "text": said, "alert": alert}
                _STATE["messages"] = (_STATE.get("messages", []) + [message])[-_MAX_MESSAGES:]

        _STATE["updated_at"] = time.time()
        _flush_locked()


def set_mic_level(rms: float) -> None:
    """Loudness of the latest microphone frame (0..1). Only this number is kept, never the audio."""
    global _MIC_LEVEL
    _MIC_LEVEL = (rms, time.monotonic())


def get_mic_level() -> float:
    """0 when no frame arrived lately (muted, paused, or Ultron is speaking)."""
    rms, at = _MIC_LEVEL
    return round(rms, 4) if time.monotonic() - at < 0.5 else 0.0


def push_hud_toast(text: str) -> None:
    """Silent HUD toast: the page shows each new ``toast.id`` once. Also logged to the chat feed."""
    with _LOCK:
        prev = _STATE.get("toast") or {}
        _STATE["toast"] = {"id": int(prev.get("id", 0)) + 1, "text": redact_secrets(text).strip()[:300]}
    update_hud_status(log_entry=f"Ultron: {text}", alert=True)


def clear_hud_logs() -> None:
    """Clear conversation history logs."""
    with _LOCK:
        _STATE["logs"], _STATE["log_times"], _STATE["messages"] = [], [], []
        _STATE["updated_at"] = time.time()
        _flush_locked()


def init_hud_status() -> None:
    """Reset to a clean default state and write it to status.json."""
    with _LOCK:
        _STATE.clear()
        _STATE.update({"state": "Idle", "phase": "idle", "channel": "", "updated_at": time.time(), "logs": [], "log_times": []})
        _flush_locked()
