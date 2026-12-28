"""Battery alerts ("tell me at 40%"), saved in ``scheduler.db`` and polled on a light daemon thread.

The database is the only copy: an alert that ``list()`` returns is one that survives a restart. The thread
only exists while at least one alert is saved. ``notify`` is injected by ``main.py`` (Telegram + HUD toast).
"""
import sqlite3
import threading
from typing import Any, Callable, Dict, List, Optional

import psutil

from src.config.log import get_logger
from src.services.scheduler import get_scheduler

logger = get_logger(__name__)

POLL_SECONDS = 45  # inside the requested 30-60 s window
REARM_MARGIN = 2  # points back past the level before an alert can fire again: readings jitter by 1%


def _remaining_ar(battery) -> str:
    secs = battery.secsleft
    if battery.power_plugged:
        return "متصل بالشاحن"
    if secs is None or secs < 0:  # psutil's UNKNOWN / UNLIMITED sentinels are negative
        return "غير معروف"
    return f"{secs // 3600} ساعة و{secs % 3600 // 60} دقيقة"


def _rows(c) -> List[Dict[str, Any]]:
    return [{"threshold_percent": r["threshold_percent"], "direction": r["direction"],
             "repeat": bool(r["repeat"]), "armed": bool(r["armed"])}
            for r in c.execute("SELECT * FROM battery_alerts ORDER BY threshold_percent, direction")]


class BatteryMonitor:
    def __init__(self, notify: Optional[Callable[[str], None]] = None, poll_seconds: float = POLL_SECONDS):
        self.notify = notify
        self._poll = poll_seconds
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @staticmethod
    def read():
        """Current psutil battery, or None on desktops / unreadable sensors."""
        try:
            return psutil.sensors_battery()
        except Exception as err:  # some platforms raise instead of returning None
            logger.debug("sensors_battery failed: %s", err)
            return None

    def add(self, threshold_percent: int, direction: str = "lte", repeat: bool = False) -> Dict[str, Any]:
        """Save an alert and return it. ValueError: bad input or no battery; sqlite3.Error / OSError: not saved.

        ``armed`` is False when the battery is already past the level: it fires on the next crossing.
        """
        try:
            level = int(threshold_percent)
        except (TypeError, ValueError):
            raise ValueError("threshold_percent must be a whole number.") from None
        if direction not in ("lte", "gte"):
            raise ValueError("direction must be 'lte' (drops to) or 'gte' (charges up to).")
        low, high = (1, 99) if direction == "lte" else (2, 100)  # beyond these the level can never be crossed
        if not low <= level <= high:
            raise ValueError(f"threshold_percent must be between {low} and {high} for direction '{direction}'.")
        battery = self.read()
        if battery is None:
            raise ValueError("This PC has no battery to monitor.")
        armed = battery.percent > level if direction == "lte" else battery.percent < level
        with self._lock:
            with get_scheduler().connect() as c:  # the same alert again only updates `repeat`: a crossing is not lost
                c.execute("INSERT INTO battery_alerts(threshold_percent,direction,repeat,armed) VALUES(?,?,?,?) "
                          "ON CONFLICT(threshold_percent,direction) DO UPDATE SET repeat=excluded.repeat",
                          (level, direction, bool(repeat), armed))
                saved = next(a for a in _rows(c) if (a["threshold_percent"], a["direction"]) == (level, direction))
            self._start_locked()
        return saved

    def list(self) -> List[Dict[str, Any]]:
        with self._lock, get_scheduler().connect() as c:
            return _rows(c)

    def clear(self, threshold_percent: Optional[int] = None) -> int:
        """Cancel all alerts, or only those at ``threshold_percent``. Returns how many were removed."""
        with self._lock, get_scheduler().connect() as c:
            return c.execute("DELETE FROM battery_alerts WHERE ? IS NULL OR threshold_percent=?",
                             (threshold_percent, threshold_percent)).rowcount

    def check(self) -> List[Dict[str, Any]]:
        """Fire every armed alert whose level is reached now, once per crossing. Returns the fired alerts."""
        battery = self.read()
        if battery is None:
            return []
        pct, plugged = battery.percent, bool(battery.power_plugged)
        fired = []
        with self._lock, get_scheduler().connect() as c:  # saved before notifying: a crash never fires it twice
            for a in _rows(c):
                level, low = a["threshold_percent"], a["direction"] == "lte"
                key = (level, a["direction"])
                back = pct - level if low else level - pct  # > 0: not reached
                if a["armed"] and back <= 0 and plugged != low:
                    fired.append(a)
                    c.execute("UPDATE battery_alerts SET armed=0 WHERE threshold_percent=? AND direction=?" if a["repeat"]
                              else "DELETE FROM battery_alerts WHERE threshold_percent=? AND direction=?", key)
                elif not a["armed"] and back >= (min(REARM_MARGIN, 100 - level) if low else REARM_MARGIN):
                    c.execute("UPDATE battery_alerts SET armed=1 WHERE threshold_percent=? AND direction=?", key)
        for _ in fired:
            text = f"تنبيه البطارية: وصلت نسبة الشحن إلى {round(pct)}% (الوقت المتبقي: {_remaining_ar(battery)})."
            try:
                if self.notify:
                    self.notify(text)
            except Exception as err:
                logger.warning("Battery alert notification failed: %s", err)
        return fired

    def start(self) -> None:
        """Resume the alerts saved by an earlier run; with none saved the thread ends at its first poll."""
        with self._lock:
            self._start_locked()

    def _start_locked(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="UltronBatteryMonitor", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self._poll):
            try:
                self.check()
                with self._lock:
                    with get_scheduler().connect() as c:
                        left = _rows(c)
                    if not left:  # nothing left to watch: let the thread end
                        self._thread = None
                        return
            except (sqlite3.Error, OSError) as err:  # e.g. a locked file: the alerts are still saved
                logger.warning("Battery alerts could not be checked, will retry: %s", err)

    def stop(self) -> None:
        self._stop.set()


_monitor = BatteryMonitor()


def get_battery_monitor() -> BatteryMonitor:
    return _monitor
