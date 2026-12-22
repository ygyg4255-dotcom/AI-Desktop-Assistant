"""Dynamic Island: a frameless top-center notch with two reactive eyes.

One fixed-size translucent canvas; the black island is painted inside it (spring expand, eased
collapse), so the window geometry never changes while animating.

Runs in its own process (``python main.py --island <parent_pid>``) so the orchestrator stays
Qt-free. It follows Ultron by polling the ``status.json`` snapshot that ``hud_status`` already
writes, so no thread in ``main.py`` ever touches Qt.
"""
import ctypes
import json
import math
import random
import sys
import time
from pathlib import Path

import psutil
from PySide6.QtCore import (Property, QEasingCurve, QPointF, QPropertyAnimation, QRect, QRectF, Qt, QTimer)
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QPainter, QPainterPath, QPen, QRadialGradient, QRegion
from PySide6.QtWidgets import QApplication, QWidget

from src.config.log import get_logger
from src.config.paths import runtime_file

logger = get_logger(__name__)
# Frozen: bundled assets live under sys._MEIPASS.
BASE_DIR = Path(getattr(sys, "_MEIPASS", None) or Path(__file__).resolve().parents[2])

COMPACT = (150, 36)  # resting size
HOVER = (210, 54)  # the single expanded size (hover / done / alert / error)
CANVAS = (260, 54)  # the window is always this big; only the painted island changes
RADIUS = 20
R_EXPANDED = 26
FPS_MS = 33
DONE_MS = 5000  # finished holds before fading back to white
ERROR_MS = 8000
HOLD_MS = 2500
MIN_SHOW_MS = 600  # an expanded island stays at least this long (anti-flicker)
COLLAPSE_MS = 340
SPRING_MS = 16
SUBSTEP = 1 / 240
SPRING_RESPONSE, SPRING_DAMPING = 0.5, 0.72
WASH_ALPHA = 55
FADE = 0.15  # per-frame easing of the shown eye color
POLL_MS = 250

STATES = ("idle", "listening", "thinking", "executing", "done", "alert", "error")
ANIMATED = {"listening", "thinking"}
IDLE_COLOR = QColor("#FFFFFF")
BLUE = QColor("#3B82F6")
EYE_COLOR = {"listening": BLUE, "thinking": BLUE, "executing": BLUE, "done": QColor("#22C55E"),
             "alert": QColor(255, 185, 70), "error": QColor("#EF4444")}
_PHASE_TO_STATE = {"listening": "listening", "thinking": "thinking", "executing_tool": "executing",
                   "awaiting_approval": "alert", "error": "error"}
EXPAND_STATES = {"alert", "done", "error"}
INDIGO = QColor("#6366F1")
WASH = {"listening": INDIGO, "thinking": INDIGO, "executing": BLUE, "alert": EYE_COLOR["alert"],
        "done": EYE_COLOR["done"], "error": EYE_COLOR["error"]}
LOOK = 4.0  # max eye travel toward the cursor, px
EYE_GAP = 11  # eye offset from center


def notch_rect(screen: QRect, size) -> QRect:
    """Horizontally centered on ``screen``, flush with its top edge (y = screen top)."""
    w, h = size
    return QRect(screen.x() + (screen.width() - w) // 2, screen.y(), w, h)


def state_for_phase(phase: str, previous: str) -> str:
    """Map a hud_status phase to an eye state; finishing a turn shows ``done`` briefly."""
    if phase == "idle":
        if previous in ("done", "error"):
            return previous  # let the revert timer hold the color, then fade to white
        return "done" if previous in ("thinking", "executing") else "idle"
    return _PHASE_TO_STATE.get(phase, previous)


def spring_step(x: float, v: float, target: float, dt: float,
                response: float = SPRING_RESPONSE, damping: float = SPRING_DAMPING):
    """Damped spring (SwiftUI response/dampingFraction), sub-stepped at 1/240 s; dt is clamped."""
    k = (2 * math.pi / response) ** 2
    c = 4 * math.pi * damping / response
    dt = max(0.0, min(dt, 1 / 15))
    steps = max(1, math.ceil(dt / SUBSTEP - 1e-9)) if dt else 0
    for _ in range(steps):
        h = dt / steps
        v += (k * (target - x) - c * v) * h
        x += v * h
    return x, v


def spring_at_rest(x: float, v: float, target: float) -> bool:
    return abs(x - target) < 0.01 and abs(v) < 0.05


class DynamicIsland(QWidget):
    def __init__(self):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
                         | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.state = "idle"
        self.panel = None  # web-HUD popup controller, created on first click
        self._p = 0.0  # 0 = compact, 1 = expanded
        self._v = 0.0
        self._expanded = False
        self._expanded_at = 0.0
        self._spring_t = 0.0
        self._wash_a = 0.0
        self._wash_color = QColor(INDIGO)
        self._shown = QColor(IDLE_COLOR)  # eased toward eye_color()
        self._hovered = False
        self._t0 = time.monotonic()
        self._blink_until = 0.0
        self._glance = QPointF(0, 0)
        self._look = QPointF(0, 0)  # eased cursor offset of the eyes
        self._look_target = QPointF(0, 0)
        self.setMouseTracking(True)

        self._frame = QTimer(self, interval=FPS_MS, timeout=self._tick)
        self._blink = QTimer(self, singleShot=True, timeout=self._start_blink)
        self._revert = QTimer(self, singleShot=True, timeout=lambda: self.set_state("idle"))
        self._spring = QTimer(self, interval=SPRING_MS, timeout=self._spring_tick)
        self._min_show = QTimer(self, singleShot=True, timeout=self._collapse_if_unwanted)
        self._collapse = QPropertyAnimation(self, b"progress", self, duration=COLLAPSE_MS, endValue=0.0)
        curve = QEasingCurve(QEasingCurve.BezierSpline)  # cubic-bezier(0.45, 0, 0.2, 1): no overshoot
        curve.addCubicBezierSegment(QPointF(0.45, 0), QPointF(0.2, 1), QPointF(1, 1))
        self._collapse.setEasingCurve(curve)
        self._collapse.finished.connect(lambda: self._apply_mask(self.island_rect()))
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
        return notch_rect(self._screen.geometry(), CANVAS)

    def recenter(self, *_):
        """The only place the geometry is set (startup / screen change), never during animation."""
        self.setGeometry(self._target_rect())
        self._apply_mask(self.island_rect())

    def island_rect(self) -> QRectF:
        p = max(0.0, self._p)
        fw, fh = HOVER
        w = min(CANVAS[0], COMPACT[0] + (fw - COMPACT[0]) * p)
        h = min(CANVAS[1], COMPACT[1] + (fh - COMPACT[1]) * p)
        return QRectF((CANVAS[0] - w) / 2, 0, w, h)

    def _apply_mask(self, rect: QRectF) -> None:
        """Clicks outside the painted island fall through (OS hit-test, no polling, 0% idle CPU).
        Only set at animation start (covering the whole motion) and at rest, never per frame."""
        self.setMask(QRegion(rect.toAlignedRect()))

    # ---- expand / collapse ----------------------------------------------------------------
    def get_progress(self) -> float:
        return self._p

    def set_progress(self, value: float) -> None:
        self._p = value
        self.update()

    progress = Property(float, get_progress, set_progress)

    def set_expanded(self, on: bool) -> None:
        self._expanded = on
        if on:
            self._collapse.stop()
            self._v = 0.0
            self._expanded_at = self._spring_t = time.monotonic()
            self._apply_mask(QRectF(0, 0, *CANVAS))
            self._spring.start()
        else:
            self._spring.stop()
            self._apply_mask(self.island_rect())  # current rect covers the whole shrink
            self._collapse.setStartValue(self._p)
            self._collapse.start()
        self.update()

    def _spring_tick(self) -> None:
        now = time.monotonic()
        self._p, self._v = spring_step(self._p, self._v, 1.0, now - self._spring_t)
        self._spring_t = now
        if spring_at_rest(self._p, self._v, 1.0):
            self._p, self._v = 1.0, 0.0
            self._spring.stop()
            self._apply_mask(self.island_rect())
        self.update()

    def _wants_expanded(self) -> bool:
        return self._hovered or self.state in EXPAND_STATES

    def _sync_expand(self) -> None:
        if self._wants_expanded():
            self._min_show.stop()
            if not self._expanded:
                self.set_expanded(True)
        elif self._expanded:
            left = MIN_SHOW_MS - (time.monotonic() - self._expanded_at) * 1000
            if left > 0:
                self._min_show.start(int(left) + 1)
            else:
                self.set_expanded(False)

    def _collapse_if_unwanted(self) -> None:
        if self._expanded and not self._wants_expanded():
            self.set_expanded(False)

    def enterEvent(self, event):
        self._hovered = True
        self._sync_expand()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self._look_target = QPointF(0, 0)
        self._sync_expand()
        self._sync_frame_timer()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.toggle_panel()
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        event.accept()  # the first press already toggled; Qt's default would toggle straight back

    def toggle_panel(self) -> None:
        if self.panel is None:
            from src.ui.island_panel import HudPopup
            self.panel = HudPopup(self)
        self.panel.toggle()

    def mouseMoveEvent(self, event):
        c = self.island_rect().center()
        d = event.position() - c
        self._look_target = QPointF(max(-LOOK, min(LOOK, d.x() / 12)), max(-LOOK, min(LOOK, d.y() / 8)))
        self._sync_frame_timer()
        super().mouseMoveEvent(event)

    # ---- state ----------------------------------------------------------------------------
    def set_state(self, state: str, hold_ms: int = 0) -> None:
        """Change the eye color; ``hold_ms`` reverts to idle afterwards."""
        if state not in STATES:
            state = "idle"
        self.state = state
        self._revert.stop()
        if state == "done":
            hold_ms = DONE_MS
        elif state == "error":
            hold_ms = max(hold_ms, ERROR_MS)
        if hold_ms:
            self._revert.start(hold_ms)
        if state == "idle":
            self._schedule_blink()
        else:
            self._blink.stop()
        self._sync_frame_timer()
        self._sync_expand()
        self.update()

    def _sync_frame_timer(self) -> None:
        """Repaint at ~30 FPS only while something moves, so idle costs nothing."""
        moving = (self.state in ANIMATED or time.monotonic() < self._blink_until
                  or (self._look_target - self._look).manhattanLength() > 0.05
                  or self._shown != self.eye_color() or self._wash_a != self._wash_target())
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
        self._fade_color()
        self._fade_wash()
        self._sync_frame_timer()
        self.update()

    def _wash_target(self) -> float:
        return float(WASH_ALPHA) if self.state in WASH else 0.0

    def _fade_wash(self) -> None:
        if self.state in WASH:
            self._wash_color = QColor(WASH[self.state])
        t = self._wash_target()
        self._wash_a = t if abs(t - self._wash_a) <= 1 else self._wash_a + (t - self._wash_a) * FADE

    def _fade_color(self) -> None:
        t, c = self.eye_color(), self._shown
        def step(a, b):  # at least 1/255 per frame so the fade always lands exactly
            d = (b - a) * FADE
            return b if abs(b - a) <= 1 else a + (d if abs(d) >= 1 else (1 if d > 0 else -1))
        self._shown = QColor(*(round(step(a, b)) for a, b in zip(c.getRgb()[:3], t.getRgb()[:3])))

    # ---- painting -------------------------------------------------------------------------
    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        island = self.island_rect()
        r = island.adjusted(0.5, -1, -0.5, -0.5)  # top border sits off-screen: flat, flush top
        radius = min(RADIUS + (R_EXPANDED - RADIUS) * min(1.0, max(0.0, self._p)), r.height())
        path = QPainterPath()
        path.moveTo(r.left(), r.top())
        path.lineTo(r.right(), r.top())
        path.lineTo(r.right(), r.bottom() - radius)
        path.quadTo(r.right(), r.bottom(), r.right() - radius, r.bottom())
        path.lineTo(r.left() + radius, r.bottom())
        path.quadTo(r.left(), r.bottom(), r.left(), r.bottom() - radius)
        path.closeSubpath()
        p.fillPath(path, QColor("#000000"))
        if self._wash_a >= 1:  # Alert Wash: soft glow rising from the bottom edge
            p.setClipPath(path)
            wash = QRadialGradient(QPointF(r.center().x(), r.bottom()), r.width() * 0.6)
            c = self._wash_color
            wash.setColorAt(0, QColor(c.red(), c.green(), c.blue(), int(self._wash_a)))
            wash.setColorAt(1, QColor(c.red(), c.green(), c.blue(), 0))
            p.fillRect(r, wash)
            p.setClipping(False)
        p.setPen(QPen(QColor(255, 255, 255, 23), 1))  # rgba(255,255,255,0.09)
        p.setBrush(Qt.NoBrush)
        p.drawPath(path)

        sc = r.height() / COMPACT[1]  # eyes scale with the animated island
        self._paint_eyes(p, r.center(), sc)
        p.end()

    def eye_color(self) -> QColor:
        """Target color of the current state."""
        return QColor(EYE_COLOR.get(self.state, IDLE_COLOR))

    def _paint_eyes(self, p: QPainter, center: QPointF, sc: float = 1.0) -> None:
        t = time.monotonic() - self._t0
        color = self._shown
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

        w, h, gap = w * sc, h * sc, EYE_GAP * sc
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
                arc = QPainterPath(c + QPointF(-5 * sc, 3 * sc))
                arc.quadTo(c + QPointF(0, -6 * sc), c + QPointF(5 * sc, 3 * sc))
                p.setBrush(Qt.NoBrush)
                p.setPen(QPen(color, 2.4 * sc, Qt.SolidLine, Qt.RoundCap))
                p.drawPath(arc)
                continue
            p.setBrush(color)
            p.drawEllipse(c, w / 2, h / 2)

    def closeEvent(self, event):
        for timer in (self._frame, self._blink, self._revert, self._spring, self._min_show):
            timer.stop()
        self._collapse.stop()
        if self.panel is not None:
            self.panel.shutdown()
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
            logger.info("Ultron exited; closing the Dynamic Island")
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
                self.island.set_state("alert", hold_ms=HOLD_MS)
        self._started = True
        phase = status.get("phase") or "idle"
        if phase != self._phase:
            self._phase = phase
            state = state_for_phase(phase, self.island.state)
            self.island.set_state(state, hold_ms=ERROR_MS if state == "error" else 0)
        if last_log != self._last_log:
            self._last_log = last_log


def run_island(parent_pid: int = 0) -> int:
    try:  # before any window so the taskbar uses the Ultron identity/icon
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Ultron.DesktopAssistant")
    except (AttributeError, OSError) as err:
        logger.debug("AppUserModelID not set: %s", err)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationDisplayName("Ultron")
    app.setWindowIcon(QIcon(str(BASE_DIR / "assets" / "ultron.ico")))
    island = DynamicIsland()
    follower = StatusFollower(island, parent_pid)
    follower.poll()
    follower.timer.start()
    island.show()
    code = app.exec()
    island.close()
    return code
