"""Popup that shows the real web HUD under the Dynamic Island, toggled by its Settings button.

The HUD lives in a WebView2 window hosted by a child process (``src/ui/hud_popup.py``) that is
started on the first click and then kept alive hidden, so later clicks show it instantly. This
class only decides where it goes and relays show/hide; Esc and click-away dismissal happen inside
the page and come back as a ``hidden`` line. ``shown`` confirms the window is up: the first open takes
seconds, and a click before that must not cancel it.
"""
import ctypes
import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import QObject, QRect, Signal
from PySide6.QtGui import QGuiApplication

from src.config.log import get_logger

logger = get_logger(__name__)

GAP = 10  # px between the island and the popup
SIZE = (1200, 720)  # the HUD's three columns clip below ~1150 px
MAX_FRACTION = 0.9  # never larger than 90% of the screen


def popup_size(screen: QRect) -> tuple:
    return min(SIZE[0], int(screen.width() * MAX_FRACTION)), min(SIZE[1], int(screen.height() * MAX_FRACTION))


def panel_rect(anchor: QRect, size: tuple, screen: QRect, gap: int = GAP) -> QRect:
    """Centered under ``anchor`` with ``gap`` px between, clamped so it never leaves ``screen``."""
    w, h = size
    x = max(screen.left(), min(anchor.x() + (anchor.width() - w) // 2, screen.right() + 1 - w))
    y = max(screen.top(), min(anchor.bottom() + 1 + gap, screen.bottom() + 1 - h))
    return QRect(x, y, w, h)


def spawn_popup() -> subprocess.Popen:
    script = [] if getattr(sys, "frozen", False) else [str(Path(__file__).resolve().parents[2] / "main.py")]
    return subprocess.Popen([sys.executable, *script, "--hud-popup"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, bufsize=1, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


class HudPopup(QObject):
    _dismissed = Signal()
    _confirmed = Signal()

    def __init__(self, island, spawn: Optional[Callable[[], subprocess.Popen]] = None):
        super().__init__(island)
        self._island, self._spawn = island, spawn or (lambda: spawn_popup())  # looked up late so tests can patch it
        self._proc: Optional[subprocess.Popen] = None
        self.is_open = False  # asked to be open
        self._shown = False  # the child confirmed the window is up
        self._dismissed.connect(self._on_dismissed)
        self._confirmed.connect(self._on_shown)

    # ---- process ----------------------------------------------------------------------------
    def _ensure_proc(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        try:
            self._proc = self._spawn()
        except OSError as err:
            logger.warning("HUD popup did not start: %s", err)
            self._proc = None
            return False
        threading.Thread(target=self._read, args=(self._proc,), daemon=True).start()
        threading.Thread(target=self._read_err, args=(self._proc,), daemon=True).start()
        return True

    def _read_err(self, proc) -> None:
        """Drain the child's stderr (also keeps the pipe from filling) and log it; a crash is never silent."""
        tail = []
        for line in getattr(proc, "stderr", None) or ():
            tail = (tail + [line.rstrip()])[-20:]
        code = proc.poll() if hasattr(proc, "poll") else None
        if code or tail:
            logger.warning("HUD popup process ended (exit %s): %s", code, " | ".join(tail) or "no stderr")

    def _read(self, proc) -> None:
        for line in proc.stdout:
            text = line.strip()
            try:
                event = json.loads(text).get("event") if text.startswith("{") else text
            except (ValueError, AttributeError):
                continue
            if event == "hidden":
                self._dismissed.emit()
            elif event == "shown":
                self._confirmed.emit()

    def _allow_focus(self) -> bool:
        """Let the child take the foreground when it opens (we own the click, so we may delegate it)."""
        try:
            ctypes.windll.user32.AllowSetForegroundWindow(self._proc.pid)
        except (OSError, AttributeError, ValueError, TypeError) as err:  # non-Windows / fake proc
            logger.debug("AllowSetForegroundWindow skipped: %s", err)
        return True

    def _send(self, **msg) -> bool:
        try:
            self._proc.stdin.write(json.dumps(msg) + "\n")
            self._proc.stdin.flush()
            return True
        except (OSError, ValueError, AttributeError) as err:  # popup died: drop the stale handle
            logger.debug("HUD popup command failed: %s", err)
            self._proc = None
            self.is_open = False
            return False

    def _on_dismissed(self) -> None:
        self.is_open = False

    def _on_shown(self) -> None:
        self._shown = True
        self._island.raise_()  # a long message can reach into the popup, which opens on top

    # ---- open / close ---------------------------------------------------------------------
    def target(self) -> QRect:
        screen = self._island.screen() or QGuiApplication.primaryScreen()
        geo = screen.geometry()
        return panel_rect(self._island.frameGeometry(), popup_size(geo), geo)

    def toggle(self) -> None:
        self.close_panel() if self.is_open and self._shown else self.open_panel()

    def open_panel(self) -> None:
        self._shown = False
        r = self.target()
        dpr = (self._island.screen() or QGuiApplication.primaryScreen()).devicePixelRatio()
        # shortcut: logical -> physical by one scale factor, exact on the primary screen; use monitor rects for mixed-DPI setups
        g = self._island.frameGeometry()
        show = dict(cmd="show", x=round(r.x() * dpr), y=round(r.y() * dpr), w=round(r.width() * dpr), h=round(r.height() * dpr),
                    island_rect=[round(v * dpr) for v in (g.x(), g.y(), g.width(), g.height())],
                    island_hwnd=int(self._island.winId()))
        for _ in range(2):  # a dead child (exit, crash, broken pipe) is respawned once, so a click always opens the HUD
            if self._ensure_proc() and self._allow_focus() and self._send(**show):
                self.is_open = True
                return

    def close_panel(self) -> None:
        if self._proc is not None:
            self._send(cmd="hide")
        self.is_open = False

    def shutdown(self) -> None:
        proc, self._proc, self.is_open = self._proc, None, False
        if proc is None:
            return
        try:
            proc.stdin.write(json.dumps({"cmd": "quit"}) + "\n")
            proc.stdin.flush()
            proc.stdin.close()
            proc.wait(timeout=3)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            proc.kill()
