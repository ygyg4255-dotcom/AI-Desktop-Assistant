"""Dynamic Island: a frameless top-center notch with two reactive eyes.

Runs in its own process (``python main.py --island <parent_pid>``) so the orchestrator stays
Qt-free. It follows Altron by polling the ``status.json`` snapshot that ``hud_status`` already
writes, so no thread in ``main.py`` ever touches Qt.
"""
import json
import math
import random
import sys
import time

import psutil
from PySide6.QtCore import QEasingCurve, QPointF, QPropertyAnimation, QRect, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPainterPath, QPen, QRadialGradient
from PySide6.QtWidgets import QApplication, QWidget

from src.config.log import get_logger
from src.config.paths import runtime_file

logger = get_logger(__name__)

COMPACT = (150, 36)
EXPANDED = (360, 68)
RADIUS = 20
FPS_MS = 33
ANIM_MS = 200
COLLAPSE_MS = 4000
DONE_MS = 1000
HOLD_MS = 4000
POLL_MS = 250

STATES = ("idle", "listening", "thinking", "executing", "done", "alert", "error")
ANIMATED = {"listening", "thinking"}
EYE_COLOR = {"executing": QColor(150, 210, 255), "alert": QColor(255, 185, 70), "error": QColor(255, 95, 95)}
_PHASE_TO_STATE = {"listening": "listening", "thinking": "thinking", "executing_tool": "executing",
                   "awaiting_approval": "alert", "error": "error"}
LOOK = 4.0  # max eye travel toward the cursor, px
EYE_GAP = (11, 130)  # eye offset from center: compact, fully expanded


def notch_rect(screen: QRect, size) -> QRect:
    """Horizontally centered on ``screen``, flush with its top edge (y = screen top)."""
    w, h = size
    return QRect(screen.x() + (screen.width() - w) // 2, screen.y(), w, h)


def state_for_phase(phase: str, previous: str) -> str:
    """Map a hud_status phase to an eye state; finishing a turn shows ``done`` briefly."""
    if phase == "idle":
        return "done" if previous in ("thinking", "executing") else "idle"
    return _PHASE_TO_STATE.get(phase, previous)


class DynamicIsland(QWidget):
    def __init__(self):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
                         | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.state = "idle"
        self.expanded = False
        self._hovered = False
        self._t0 = time.monotonic()
        self._blink_until = 0.0
        self._glance = QPointF(0, 0)
        self._look = QPointF(0, 0)  # eased cursor offset of the eyes
        self._look_target = QPointF(0, 0)
        self.setMouseTracking(True)

        self._frame = QTimer(self, interval=FPS_MS, timeout=self._tick)
        self._blink = QTimer(self, singleShot=True, timeout=self._start_blink)
        self._collapse = QTimer(self, singleShot=True, timeout=self._auto_collapse)
        self._revert = QTimer(self, singleShot=True, timeout=lambda: self.set_state("idle"))
        self._anim = QPropertyAnimation(self, b"geometry", self, duration=ANIM_MS,
                                        easingCurve=QEasingCurve.OutCubic)
        # translucent layered windows on Windows leave a stale shell unless every geometry step repaints
        self._anim.valueChanged.connect(lambda *_: self.update())
        self._anim.finished.connect(self.update)

        app = QGuiApplication.instance()
        app.primaryScreenChanged.connect(self._watch_screen)
        self._screen = None
        self._watch_screen(QGuiApplication.primaryScreen())
        self.setGeometry(self._target_rect())
        self._schedule_blink()

    # ---- geometry -------------------------------------------------------------------------
    def _watch_screen(self, screen) -> None:
        if self._screen is not None:
            self._screen.geometryChanged.disconnect(self.recenter)
        self._screen = screen
        screen.geometryChanged.connect(self.recenter)
        self.recenter()

    def _target_rect(self) -> QRect:
        return notch_rect(self._screen.geometry(), EXPANDED if self.expanded else COMPACT)

    def recenter(self, *_):
        self._anim.stop()
        self.setGeometry(self._target_rect())

    def set_expanded(self, expanded: bool) -> None:
        if expanded == self.expanded:
            return
        self.expanded = expanded
        if not expanded:
            self._sync_frame_timer()
        self._anim.stop()
        self._anim.setStartValue(self.geometry())
        self._anim.setEndValue(self._target_rect())
        self._anim.start()

    def _auto_collapse(self) -> None:
        if not self._hovered and self.state != "executing":
            self.set_expanded(False)

    def enterEvent(self, event):
        self._hovered = True
        self._collapse.stop()  # hovering never expands; it only keeps an open notch from closing
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self._look_target = QPointF(0, 0)
        self._sync_frame_timer()
        if self.expanded and self.state != "executing":
            self._collapse.start(COLLAPSE_MS)
        super().leaveEvent(event)

    def mouseMoveEvent(self, event):
        c = QPointF(self.rect().center())
        d = event.position() - c
        self._look_target = QPointF(max(-LOOK, min(LOOK, d.x() / 12)), max(-LOOK, min(LOOK, d.y() / 8)))
        self._sync_frame_timer()
        super().mouseMoveEvent(event)

    # ---- state ----------------------------------------------------------------------------
    def set_state(self, state: str, expand: bool = False, hold_ms: int = 0) -> None:
        """Change the eyes; ``expand`` opens the notch, ``hold_ms`` reverts to idle afterwards."""
        if state not in STATES:
            state = "idle"
        self.state = state
        self._revert.stop()
        if state == "done":
            hold_ms = DONE_MS
        if hold_ms:
            self._revert.start(hold_ms)
        if expand or state == "executing":
            self._collapse.stop()
            self.set_expanded(True)
        if state != "executing" and self.expanded:
            self._collapse.start(COLLAPSE_MS)
        if state == "idle":
            self._schedule_blink()
        else:
            self._blink.stop()
        self._sync_frame_timer()
        self.update()

    def _sync_frame_timer(self) -> None:
        """Repaint at ~30 FPS only while something moves, so idle costs nothing."""
        moving = (self.state in ANIMATED or time.monotonic() < self._blink_until
                  or (self._look_target - self._look).manhattanLength() > 0.05)
        if moving and not self._frame.isActive():
            self._frame.start()
        elif not moving:
            self._frame.stop()

    def _schedule_blink(self) -> None:
        self._blink.start(random.randint(3000, 6000))

    def _start_blink(self) -> None:
        self._blink_until = time.monotonic() + 0.18
        if random.random() < 0.4:
            self._glance = QPointF(random.uniform(-2.5, 2.5), random.uniform(-1.5, 1))
        self._sync_frame_timer()
        self._schedule_blink()

    def _tick(self) -> None:
        self._look += (self._look_target - self._look) * 0.3
        self._sync_frame_timer()
        self.update()

    # ---- painting -------------------------------------------------------------------------
    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, -1, -0.5, -0.5)  # top border sits off-screen: flat, flush top
        path = QPainterPath()
        path.moveTo(r.left(), r.top())
        path.lineTo(r.right(), r.top())
        path.lineTo(r.right(), r.bottom() - RADIUS)
        path.quadTo(r.right(), r.bottom(), r.right() - RADIUS, r.bottom())
        path.lineTo(r.left() + RADIUS, r.bottom())
        path.quadTo(r.left(), r.bottom(), r.left(), r.bottom() - RADIUS)
        path.closeSubpath()
        p.fillPath(path, QColor(18, 18, 28, 195))
        p.setPen(QPen(QColor(255, 255, 255, 18), 3))  # soft inner glow
        p.drawPath(path)
        p.setPen(QPen(QColor(255, 255, 255, 70), 1))
        p.drawPath(path)

        self._paint_eyes(p, r.center())
        p.end()

    def eye_gap(self) -> float:
        """Half the distance between the eyes; follows the window width, so it glides with the expand animation."""
        k = (self.width() - COMPACT[0]) / (EXPANDED[0] - COMPACT[0])
        return EYE_GAP[0] + max(0.0, min(1.0, k)) * (EYE_GAP[1] - EYE_GAP[0])

    def eye_color(self) -> QColor:
        return QColor(EYE_COLOR.get(self.state, QColor(255, 255, 255)))

    def _paint_eyes(self, p: QPainter, center: QPointF) -> None:
        t = time.monotonic() - self._t0
        color = self.eye_color()
        w, h, glow = 8.0, 14.0, 0.55
        offset = QPointF(self._glance) + self._look
        if self.state == "listening":
            w, h, glow = 9.5, 16.0, 0.55 + 0.35 * (0.5 + 0.5 * math.sin(t * 3))
        elif self.state == "thinking":
            offset = QPointF(3.5 * math.sin(t * 2.2), -2.0)
        elif self.state == "executing":
            h = 9.0
        elif self.state in ("alert", "error"):
            glow = 0.9
        if self.state == "idle" and time.monotonic() < self._blink_until:
            h = 2.0

        gap = self.eye_gap()
        for dx in (-gap, gap):
            c = center + QPointF(dx, 0) + offset
            r = max(w, h) * 0.7
            halo = QRadialGradient(c, r)
            halo.setColorAt(0, QColor(color.red(), color.green(), color.blue(), int(110 * glow)))
            halo.setColorAt(1, QColor(color.red(), color.green(), color.blue(), 0))
            p.setPen(Qt.NoPen)
            p.setBrush(halo)
            p.drawEllipse(c, r, r)
            if self.state == "done":  # happy ^ ^ arcs
                arc = QPainterPath(c + QPointF(-5, 3))
                arc.quadTo(c + QPointF(0, -6), c + QPointF(5, 3))
                p.setBrush(Qt.NoBrush)
                p.setPen(QPen(color, 2.4, Qt.SolidLine, Qt.RoundCap))
                p.drawPath(arc)
                continue
            p.setBrush(color)
            p.drawEllipse(c, w / 2, h / 2)

    def closeEvent(self, event):
        for timer in (self._frame, self._blink, self._collapse, self._revert):
            timer.stop()
        self._anim.stop()
        super().closeEvent(event)


class StatusFollower:
    """Polls status.json (mtime only, cheap) and drives the island; quits when the parent dies."""

    def __init__(self, island: DynamicIsland, parent_pid: int = 0, path=None):
        self.island = island
        self.parent_pid = parent_pid
        self.path = path or runtime_file("status.json")
        self._mtime = None
        self._phase = None
        self._toast_id = None
        self._started = False
        self._last_log = None
        self.timer = QTimer(island, interval=POLL_MS, timeout=self.poll)

    def poll(self) -> None:
        if self.parent_pid and not psutil.pid_exists(self.parent_pid):
            logger.info("Altron exited; closing the Dynamic Island")
            self.timer.stop()
            QApplication.quit()
            return
        try:
            mtime = self.path.stat().st_mtime_ns
            if mtime == self._mtime:
                return
            status = json.loads(self.path.read_text(encoding="utf-8"))
            self._mtime = mtime
        except (OSError, ValueError) as err:  # missing or mid-write: try again next tick
            logger.debug("Dynamic Island could not read status: %s", err)
            return
        self.apply(status)

    def apply(self, status: dict) -> None:
        logs = status.get("logs") or []
        last_log = logs[-1] if logs else ""
        toast = status.get("toast") or {}
        if toast.get("id", self._toast_id) != self._toast_id:
            self._toast_id = toast["id"]
            if self._started and toast.get("text"):  # battery / reminder alerts; none replayed at startup
                self.island.set_state("alert", True, hold_ms=HOLD_MS)
        self._started = True
        phase = status.get("phase") or "idle"
        if phase != self._phase:
            self._phase = phase
            state = state_for_phase(phase, self.island.state)
            self.island.set_state(state, state in ("alert", "error"), hold_ms=HOLD_MS if state == "error" else 0)
        if last_log != self._last_log:
            if self._last_log is not None and last_log.startswith("Telegram: "):
                self.island.set_state(self.island.state, True)
            self._last_log = last_log


def run_island(parent_pid: int = 0) -> int:
    app = QApplication.instance() or QApplication(sys.argv[:1])
    island = DynamicIsland()
    follower = StatusFollower(island, parent_pid)
    follower.poll()
    follower.timer.start()
    island.show()
    code = app.exec()
    island.close()
    return code
