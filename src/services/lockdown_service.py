"""Lockdown / Guard mode: lock the PC, then alert the owner on Telegram when someone touches it.

Polls ``GetLastInputInfo`` once a second (no global hooks). Camera, Telegram and speech are
injected-or-lazy and fail open: a broken camera still yields a text alert, and nothing here
may crash the monitor thread.
"""
import ctypes
import os
import threading
import time
from datetime import datetime
from typing import Callable, Dict, Optional

from src.config.log import get_logger
from src.config.paths import runtime_file

logger = get_logger(__name__)

GRACE_SECONDS = 5.0
POLL_SECONDS = 1.0
COOLDOWN_SECONDS = 20.0


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


def _lock_workstation() -> bool:
    try:
        return bool(ctypes.windll.user32.LockWorkStation())
    except Exception as err:  # non-Windows / no desktop session
        logger.warning("LockWorkStation failed: %s", err)
        return False


def _last_input_tick() -> int:
    """Tick count (ms) of the most recent keyboard/mouse input; 0 if unreadable."""
    try:
        info = _LASTINPUTINFO(ctypes.sizeof(_LASTINPUTINFO), 0)
        if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return info.dwTime
    except Exception as err:
        logger.debug("GetLastInputInfo failed: %s", err)
    return 0


def _capture_photo() -> Optional[str]:
    """Save one webcam frame under the runtime dir and return its path (None on any failure)."""
    from src.services.camera_service import get_camera_service
    cam = get_camera_service()
    started = False
    try:
        if not cam.is_running:
            if not cam.start():
                return None
            started = True
        path = runtime_file("lockdown_snapshot.jpg")
        path.write_bytes(cam.get_latest_jpeg(wait=3.0))
        return str(path)
    except Exception as err:
        logger.warning("Lockdown snapshot failed: %s", err)
        return None
    finally:
        if started:
            cam.stop()


def _send_photo(path: str, caption: str) -> bool:
    from src.services.telegram_service import send_telegram_photo
    return send_telegram_photo(path, caption)


def _send_text(text: str) -> bool:
    from src.services.telegram_service import send_telegram_message
    return send_telegram_message(text)


class LockdownService:
    def __init__(self, grace: float = GRACE_SECONDS, poll: float = POLL_SECONDS,
                 cooldown: float = COOLDOWN_SECONDS, clock: Callable[[], float] = time.monotonic):
        self.grace, self.poll, self.cooldown, self._clock = grace, poll, cooldown, clock
        self.speak: Optional[Callable[[str], None]] = None  # injected by main.py (TTSManager.speak)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._armed_at = 0.0
        self._last_alert = float("-inf")
        self.alerts_sent = 0

    # --------------------------------------------------------------- public
    def arm(self) -> Dict:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self._status_locked()
            self._stop = stop = threading.Event()
            self._armed_at = self._clock()
            self._last_alert = float("-inf")
            self.alerts_sent = 0
            locked = _lock_workstation()
            self._thread = threading.Thread(target=self._run, args=(stop,), name="UltronLockdown", daemon=True)
            self._thread.start()
            status = self._status_locked()
            status["locked"] = locked
            return status

    def disarm(self) -> Dict:
        with self._lock:
            thread = self._thread
            self._stop.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=self.poll + 2)
        with self._lock:
            self._thread = None
            return self._status_locked()

    def status(self) -> Dict:
        with self._lock:
            return self._status_locked()

    # -------------------------------------------------------------- internals
    def _status_locked(self) -> Dict:
        active = self._thread is not None and self._thread.is_alive() and not self._stop.is_set()
        return {"active": active, "alerts_sent": self.alerts_sent}

    def _run(self, stop: threading.Event) -> None:
        if stop.wait(self.grace):  # the owner's own last keystroke must not count
            return
        baseline = _last_input_tick()
        while not stop.wait(self.poll):
            try:
                tick = _last_input_tick()
                if tick and tick != baseline:
                    baseline = tick
                    self._on_input()
            except Exception as err:  # the guard must outlive any single failure
                logger.warning("Lockdown monitor error: %s", err)

    def _on_input(self) -> None:
        now = self._clock()
        if now - self._last_alert < self.cooldown:
            return
        self._last_alert = now
        caption = f"⚠️ Ultron Lockdown: input detected on your PC at {datetime.now():%Y-%m-%d %H:%M:%S}."
        photo = _capture_photo()
        sent = False
        try:
            sent = _send_photo(photo, caption) if photo else False
            if not sent:  # no camera or upload failed: still alert in text
                sent = _send_text(caption + ("" if photo else " (no camera snapshot)"))
        except Exception as err:
            logger.warning("Lockdown Telegram alert failed: %s", err)
        finally:
            if photo:  # N-25: the intruder snapshot must not linger on disk
                try:
                    os.remove(photo)
                except FileNotFoundError:
                    pass
                except OSError as err:
                    logger.warning("Lockdown snapshot cleanup failed: %s", err)
        if sent:
            self.alerts_sent += 1
        if self.speak:
            try:
                self.speak("Warning. This computer is locked down. The owner has been notified.")
            except Exception as err:
                logger.debug("Lockdown speech failed: %s", err)


_service = LockdownService()


def get_lockdown_service() -> LockdownService:
    return _service
