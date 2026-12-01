"""One-shot battery alerts ("tell me at 40%") polled on a light daemon thread.

The thread only exists while at least one alert is active. ``notify`` is injected by ``main.py``
(Telegram + HUD toast), so this module has no I/O of its own besides ``psutil``.
"""
import threading
from typing import Callable, Dict, List, Optional

import psutil

from src.config.log import get_logger

logger = get_logger(__name__)

POLL_SECONDS = 45  # inside the requested 30-60 s window


def _remaining_ar(battery) -> str:
    secs = battery.secsleft
    if battery.power_plugged:
        return "متصل بالشاحن"
    if secs is None or secs < 0:  # psutil's UNKNOWN / UNLIMITED sentinels are negative
        return "غير معروف"
    return f"{secs // 3600} ساعة و{secs % 3600 // 60} دقيقة"


class BatteryMonitor:
    def __init__(self, notify: Optional[Callable[[str], None]] = None, poll_seconds: float = POLL_SECONDS):
        self.notify = notify
        self._poll = poll_seconds
        self._alerts: List[Dict] = []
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

    def add(self, percent: int, mode: str = "auto") -> Dict:
        """Register an alert and return it. Raises ValueError on bad input or no battery."""
        percent = int(percent)
        if not 1 <= percent <= 100:
            raise ValueError("percent must be between 1 and 100.")
        if mode not in ("auto", "below", "above"):
            raise ValueError("mode must be 'below', 'above' or 'auto'.")
        battery = self.read()
        if battery is None:
            raise ValueError("This PC has no battery to monitor.")
        if mode == "auto":
            mode = "above" if percent > battery.percent else "below"
        alert = {"percent": percent, "mode": mode}
        with self._lock:
            if alert not in self._alerts:
                self._alerts.append(alert)
            self._start_locked()
        return alert

    def list(self) -> List[Dict]:
        with self._lock:
            return [dict(a) for a in self._alerts]

    def clear(self, percent: Optional[int] = None) -> int:
        """Cancel all alerts, or only those at ``percent``. Returns how many were removed."""
        with self._lock:
            keep = [a for a in self._alerts if percent is not None and a["percent"] != int(percent)]
            removed = len(self._alerts) - len(keep)
            self._alerts = keep
            return removed

    def check(self) -> List[Dict]:
        """Fire and drop every alert whose condition holds now. Returns the fired alerts."""
        battery = self.read()
        if battery is None:
            return []
        plugged, pct = bool(battery.power_plugged), battery.percent
        with self._lock:
            fired = [a for a in self._alerts
                     if (a["mode"] == "below" and not plugged and pct <= a["percent"])
                     or (a["mode"] == "above" and plugged and pct >= a["percent"])]
            self._alerts = [a for a in self._alerts if a not in fired]
        for alert in fired:
            text = f"تنبيه البطارية: وصلت نسبة الشحن إلى {round(pct)}% (الوقت المتبقي: {_remaining_ar(battery)})."
            try:
                if self.notify:
                    self.notify(text)
            except Exception as err:
                logger.warning("Battery alert notification failed: %s", err)
        return fired

    def _start_locked(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="AltronBatteryMonitor", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self._poll):
            self.check()
            with self._lock:
                if not self._alerts:  # nothing left to watch: let the thread end
                    self._thread = None
                    return

    def stop(self) -> None:
        self._stop.set()


_monitor = BatteryMonitor()


def get_battery_monitor() -> BatteryMonitor:
    return _monitor
