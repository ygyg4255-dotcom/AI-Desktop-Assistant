"""Dynamic Island: a slim black bar docked at the top center of the screen. A click expands it.

Expanded, it shows four small bars that follow the microphone and a Settings button, the only thing that
opens the web HUD. An unread message (reply, alert, approval) expands it too: its full text stands under the
waveform and the island grows downward to fit. Once read it is hidden with the island and shown again with it,
until a newer message takes its place. Black and light gray in every state; no color means anything.

The black island is painted on a translucent window (spring expand, eased collapse). The window is resized only
before the island grows and after it has shrunk, never while it moves.

Runs in its own process (``python main.py --island <parent_pid>``) so the orchestrator stays
Qt-free. It follows Ultron by polling the ``status.json`` snapshot that ``hud_status`` already
writes, so no thread in ``main.py`` ever touches Qt.
"""
import ctypes
import json
import math
import sys
import time
from collections import deque
from pathlib import Path

import psutil
from PySide6.QtCore import (Property, QEasingCurve, QPointF, QPropertyAnimation, QRect, QRectF, Qt, QTimer, QUrl)
from PySide6.QtGui import (QAbstractTextDocumentLayout, QColor, QFontMetricsF, QGuiApplication, QIcon, QImage, QPainter,
                           QPainterPath, QPalette, QPen, QPolygonF, QRegion, QTextBlockFormat, QTextCursor,
                           QTextDocument)
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkProxy, QNetworkRequest
from PySide6.QtWidgets import QAbstractButton, QApplication, QWidget

from src.config.log import get_logger
from src.config.paths import runtime_file
from src.ui.hud_popup import OutsideClickWatcher, hud_url

logger = get_logger(__name__)
# Frozen: bundled assets live under sys._MEIPASS.
BASE_DIR = Path(getattr(sys, "_MEIPASS", None) or Path(__file__).resolve().parents[2])

COMPACT = (196, 10)  # resting size: a slim bar
EXPANDED = (326, 36)  # expanded size; a message makes it taller, never wider
CANVAS = (336, 36)  # the window without a message; the extra width is for the spring's overshoot
MAX_HEIGHT = 0.9  # of the screen; a longer message scrolls with the mouse wheel
RADIUS = 26
COLLAPSE_MS = 340
SPRING_MS = 16
SUBSTEP = 1 / 240
SPRING_RESPONSE, SPRING_DAMPING = 0.5, 0.72
POLL_MS = 250
LEVEL_MS = 100  # one waveform bar per microphone sample
OUTSIDE_MS = 30
BARS, BAR_W, BAR_STEP, BAR_MIN, BAR_MAX = 4, 3, 5, 4, 16
SETTINGS_RECT = (288, 3, 30, 30)
TEXT_X, TEXT_Y, TEXT_W, TEXT_BOTTOM = 24, 36, 288, 16  # the message; multiples of 4 keep it sharp at 125% scaling
INK = 4  # room above and below the lines for high marks and low tails; also a multiple of 4
WAVE_X = TEXT_X  # above the start of the message, as far from the left edge as the gear is from the right
SURFACE, LIGHT = QColor("#0A0A0A"), QColor("#EDEDED")


def notch_rect(screen: QRect, size) -> QRect:
    """Horizontally centered on ``screen``, flush with its top edge (y = screen top)."""
    w, h = size
    return QRect(screen.x() + (screen.width() - w) // 2, screen.y(), w, h)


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


def _gear(center: float, radius: float) -> QPainterPath:
    """Eight teeth around a round hole (odd-even fill)."""
    path = QPainterPath()
    path.addPolygon(QPolygonF([
        QPointF(center + radius * r * math.cos(math.radians(45 * tooth + deg)),
                center + radius * r * math.sin(math.radians(45 * tooth + deg)))
        for tooth in range(8) for deg, r in ((-15, 0.74), (-8, 1.0), (8, 1.0), (15, 0.74))]))
    path.addEllipse(QPointF(center, center), radius * 0.36, radius * 0.36)
    return path


class SettingsButton(QAbstractButton):
    """The gear on the expanded island: the only thing that opens the web HUD."""

    def __init__(self, island: "DynamicIsland"):
        super().__init__(island)
        self.setAccessibleName("Settings")
        self.setAttribute(Qt.WA_Hover)  # repaint when the cursor enters or leaves
        self.setGeometry(*SETTINGS_RECT)
        self.hide()

    def mouseDoubleClickEvent(self, event):
        event.accept()  # a double-click counts as one click, like on the island

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setOpacity(self.parent().content_opacity())
        if self.underMouse():
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 255, 255, 30))
            p.drawEllipse(self.rect())
        p.fillPath(_gear(self.width() / 2, 8.5), QColor(255, 255, 255, 255 if self.underMouse() else 190))
        p.end()


class DynamicIsland(QWidget):
    def __init__(self):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
                         | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.panel = None  # web-HUD popup controller, created by the first click on Settings
        self._open = False  # the user clicked it open
        self._listening = False  # Ultron is hearing the user
        self._messages = {}  # text -> is it a reply? Kept when the island closes, until a newer message arrives
        self._unread = False  # the messages keep the island open: no click has closed it since the last one came
        self._levels = deque([0.0] * BARS, maxlen=BARS)  # bar heights 0..1, newest last
        self._p = 0.0  # 0 = compact, 1 = expanded
        self._v = 0.0
        self._h = self._full_h = EXPANDED[1]  # expanded height: now, and what the messages need
        self._hv = 0.0
        self._expanded = False
        self._spring_t = 0.0
        self._text = ""
        self._overflow = self._scroll = 0.0  # text height the screen has no room for, and how much of it was scrolled
        self._doc = QTextDocument(self)  # wraps the text, also Arabic and long paths
        font = self.font()
        font.setPointSizeF(font.pointSizeF() + 1)
        self._line = QTextBlockFormat()  # the line height of this size, for larger letters: the island gets no taller
        self._line.setLineHeight(math.ceil(QFontMetricsF(font).lineSpacing()),
                                 QTextBlockFormat.LineHeightTypes.FixedHeight.value)
        font.setPointSizeF(font.pointSizeF() + 1)
        self._doc.setDefaultFont(font)
        self._doc.setDocumentMargin(0)
        self._doc.setTextWidth(TEXT_W)
        self.settings = SettingsButton(self)
        self.settings.clicked.connect(self.toggle_panel)
        self._net = QNetworkAccessManager(self)
        self._net.setProxy(QNetworkProxy(QNetworkProxy.NoProxy))  # loopback only
        self._net.finished.connect(self._on_level)

        self._level = QTimer(self, singleShot=True, interval=LEVEL_MS, timeout=self._ask_level)
        self._watcher = None
        self._outside = QTimer(self, interval=OUTSIDE_MS, timeout=self._check_outside)
        self._spring = QTimer(self, interval=SPRING_MS, timeout=self._spring_tick)
        self._collapse = QPropertyAnimation(self, b"progress", self, duration=COLLAPSE_MS, endValue=0.0)
        curve = QEasingCurve(QEasingCurve.BezierSpline)  # cubic-bezier(0.45, 0, 0.2, 1): no overshoot
        curve.addCubicBezierSegment(QPointF(0.45, 0), QPointF(0.2, 1), QPointF(1, 1))
        self._collapse.setEasingCurve(curve)
        self._collapse.finished.connect(self._rest)
        app = QGuiApplication.instance()
        app.primaryScreenChanged.connect(self._watch_screen)
        self._screen = None
        self._watch_screen(QGuiApplication.primaryScreen())

    # ---- geometry -------------------------------------------------------------------------
    def _watch_screen(self, screen) -> None:
        if self._screen is not None:
            self._screen.geometryChanged.disconnect(self.recenter)
        self._screen = screen
        screen.geometryChanged.connect(self.recenter)
        self.recenter()

    def recenter(self, *_):
        """Startup / screen change."""
        self._fit_text()
        self._h = self._full_h
        self._rest()

    def island_rect(self) -> QRectF:
        p = max(0.0, self._p)
        w = min(CANVAS[0], COMPACT[0] + (EXPANDED[0] - COMPACT[0]) * p)
        h = min(self.height(), COMPACT[1] + (self._h - COMPACT[1]) * p)
        return QRectF((CANVAS[0] - w) / 2, 0, w, h)

    def _set_height(self, height: int) -> None:
        self.setGeometry(notch_rect(self._screen.geometry(), (CANVAS[0], height)))

    def _apply_mask(self, rect: QRectF) -> None:
        """Clicks outside the painted island fall through (OS hit-test, no polling, 0% idle CPU).
        Only set at animation start (covering the whole motion) and at rest, never per frame."""
        self.setMask(QRegion(rect.toAlignedRect()))

    def _rest(self) -> None:
        """Nothing moves any more: the window ends where the island ends."""
        self._set_height(self._full_h if self._expanded else CANVAS[1])
        self._apply_mask(self.island_rect())

    def _fit_text(self) -> None:
        """Lay out the messages and find the height that shows them in full."""
        wanted = self._wanted()
        text = "\n\n".join(sorted(self._messages, key=self._messages.get))  # the reply last: it can be long
        self.setAccessibleName(text if wanted else "")  # it is painted, so a screen reader would find nothing
        if not wanted:
            return  # closing: the old text fades with the island
        if text != self._text:
            self._text, self._scroll = text, 0.0
            self._doc.setPlainText(text)
            cursor = QTextCursor(self._doc)
            cursor.select(QTextCursor.Document)
            cursor.mergeBlockFormat(self._line)
        needed = math.ceil(TEXT_Y + self._doc.size().height() + TEXT_BOTTOM) if text else EXPANDED[1]
        self._full_h = min(needed, int(self._screen.geometry().height() * MAX_HEIGHT))
        self._overflow = needed - self._full_h

    # ---- expand / collapse ----------------------------------------------------------------
    def get_progress(self) -> float:
        return self._p

    def set_progress(self, value: float) -> None:
        self._p = value
        self.settings.setVisible(self.content_opacity() > 0)
        self.update()

    progress = Property(float, get_progress, set_progress)

    def content_opacity(self) -> float:
        """The waveform and the button appear once the island is big enough to hold them."""
        return max(0.0, min(1.0, (self._p - 0.7) / 0.3))

    def set_expanded(self, on: bool) -> None:
        self._expanded = on
        if on:
            self._v = 0.0
            self._levels.extend([0.0] * BARS)  # not what was heard the last time it was open
            self._grow()
        else:
            self._level.stop()
            self._spring.stop()
            self._apply_mask(self.island_rect())  # current rect covers the whole shrink
            self._collapse.setStartValue(self._p)
            self._collapse.start()

    def _grow(self) -> None:
        """Spring to the expanded size, also from the height of one message to that of the next."""
        self._collapse.stop()
        if self._p <= 0:  # from the slim bar: no detour over the last height
            self._h, self._hv = self._full_h, 0.0
        self._set_height(max(self.height(), self._full_h))  # room for the whole motion
        self._apply_mask(QRectF(self.rect()))
        self._spring_t = time.monotonic()
        self._spring.start()

    def _spring_tick(self) -> None:
        now = time.monotonic()
        dt, self._spring_t = now - self._spring_t, now
        p, self._v = spring_step(self._p, self._v, 1.0, dt)
        self._h, self._hv = spring_step(self._h, self._hv, self._full_h, dt)
        # The height is in pixels, not 0..1: at rest within one pixel.
        settled = spring_at_rest(p, self._v, 1.0) and spring_at_rest(self._h / 100, self._hv / 100, self._full_h / 100)
        if settled:
            p, self._v, self._h, self._hv = 1.0, 0.0, self._full_h, 0.0
            self._spring.stop()
        self.set_progress(p)
        if settled:
            self._rest()

    def toggle(self) -> None:
        """A click on the island: open it, or close it and count its messages as seen (they are kept)."""
        self._open = not self._expanded
        if not self._open:
            self._unread = False
        self._refresh()

    def _check_outside(self) -> None:
        if self._watcher.should_dismiss():
            self._open = False
            self._refresh()

    def wheelEvent(self, event):
        self._scroll = max(0.0, min(self._overflow, self._scroll - event.angleDelta().y() / 2))  # 0 when all of it fits
        self.update()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.toggle()
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        event.accept()  # the first press already toggled; Qt's default would toggle straight back

    def toggle_panel(self) -> None:
        if self.panel is None:
            from src.ui.island_panel import HudPopup
            self.panel = HudPopup(self)
        self.panel.toggle()

    # ---- messages -------------------------------------------------------------------------
    def notify(self, text: str, reply: bool = False) -> None:
        """Show ``text`` until the user clicks the island. It replaces what was read; a reply also an unread reply,
        never an unread alert."""
        if not self._unread:
            self._messages.clear()
        elif reply:
            self._messages = {t: r for t, r in self._messages.items() if not r}
        self._messages[text] = reply and self._messages.get(text, True)  # an approval's question is also the turn's reply
        self._unread = True
        self._open = False  # from here on the message keeps it open, not the user
        self.raise_()  # an open HUD popup lies on top of the place where the island grows
        self._refresh()

    def withdraw(self, text: str) -> None:
        """The message no longer applies, e.g. the approval was answered in Telegram."""
        self._messages.pop(text, None)
        self._refresh()

    def set_listening(self, on: bool) -> None:
        self._listening = on
        self._refresh()

    def _wanted(self) -> bool:
        """Should it be expanded: by the user's click, or by a message that was not read yet?"""
        return self._open or self._unread and bool(self._messages)

    def _refresh(self) -> None:
        wanted = self._wanted()
        self._fit_text()
        if wanted != self._expanded:
            self.set_expanded(wanted)
        elif wanted and self._h != self._full_h:
            self._grow()
        if self._open and not self._outside.isActive():
            self._watcher = OutsideClickWatcher(ctypes.windll.user32, int(self.winId()))
            self._outside.start()
        elif not self._open:
            self._outside.stop()
        if self._listens() and not self._level.isActive():
            self._level.start()
        self.update()

    # ---- microphone level -----------------------------------------------------------------
    def _listens(self) -> bool:
        """Sample only while the user has it open or is speaking: an unread message may wait for hours."""
        return self._expanded and (self._open or self._listening)

    def _ask_level(self) -> None:
        """Ask Ultron's HUD server how loud the microphone is: one number, never audio."""
        base, token = hud_url().split("#token=")
        if not token:
            return  # not started by Ultron: the line stays flat
        request = QNetworkRequest(QUrl(base + "level"))
        request.setRawHeader(b"X-HUD-Token", token.encode())
        request.setTransferTimeout(1000)
        self._net.get(request)

    def _on_level(self, reply) -> None:
        try:
            rms = float(json.loads(reply.readAll().data())["level"])
        except (ValueError, KeyError):  # server busy or gone: a flat line, not a guess
            rms = 0.0
        reply.deleteLater()
        if self._listens():
            self.push_level(rms)
            self._level.start()
        else:
            self._levels.extend([0.0] * BARS)  # no frozen bars
            self.update()

    def push_level(self, rms: float) -> None:
        """Add the newest bar, on the same loudness curve as the HUD waveform."""
        self._levels.append(min(1.0, math.sqrt(max(0.0, rms) * 6)))
        self.update()

    # ---- painting -------------------------------------------------------------------------
    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = self.island_rect().adjusted(0.5, -1, -0.5, -0.5)  # top border sits off-screen: flat, flush top
        radius = min(RADIUS, r.height())
        path = QPainterPath()
        path.moveTo(r.left(), r.top())
        path.lineTo(r.right(), r.top())
        path.lineTo(r.right(), r.bottom() - radius)
        path.quadTo(r.right(), r.bottom(), r.right() - radius, r.bottom())
        path.lineTo(r.left() + radius, r.bottom())
        path.quadTo(r.left(), r.bottom(), r.left(), r.bottom() - radius)
        path.closeSubpath()
        p.fillPath(path, SURFACE)
        p.setClipPath(path)
        self._paint_waveform(p)
        self._paint_text(p)
        p.setClipping(False)
        p.setPen(QPen(QColor(255, 255, 255, 23), 1))  # rgba(255,255,255,0.09)
        p.setBrush(Qt.NoBrush)
        p.drawPath(path)
        p.end()

    def _paint_text(self, p: QPainter) -> None:
        view = self.island_rect().height() - TEXT_BOTTOM - TEXT_Y
        if not self.content_opacity() or view <= 0:
            return
        # Through a gray image: Windows colors emoji (the check mark of a reply is green) and the edges of letters.
        dpr = self.devicePixelRatioF()
        gray = QImage(math.ceil(TEXT_W * dpr), math.ceil((view + 2 * INK) * dpr), QImage.Format_Grayscale8)
        gray.setDevicePixelRatio(dpr)
        gray.fill(SURFACE)
        text = QPainter(gray)
        text.setOpacity(self.content_opacity())
        text.translate(0, INK - self._scroll)
        context = QAbstractTextDocumentLayout.PaintContext()
        context.palette.setColor(QPalette.Text, LIGHT)
        self._doc.documentLayout().draw(text, context)
        text.end()
        p.drawImage(QPointF(TEXT_X, TEXT_Y - INK), gray)
        if self._overflow:  # a scroll bar, so it is clear that there is more
            bar = view * view / (view + self._overflow)
            c = QColor(LIGHT)
            c.setAlphaF(0.4 * self.content_opacity())
            p.fillRect(QRectF(TEXT_X + TEXT_W + 6, TEXT_Y + (view - bar) * self._scroll / self._overflow, 2, bar), c)

    def _paint_waveform(self, p: QPainter) -> None:
        """The last four microphone samples, newest on the right."""
        if not self.content_opacity():
            return
        p.setPen(Qt.NoPen)
        c = QColor(LIGHT)
        c.setAlphaF(self.content_opacity())
        p.setBrush(c)
        for i, level in enumerate(self._levels):
            h = BAR_MIN + (BAR_MAX - BAR_MIN) * level
            p.drawRoundedRect(QRectF(WAVE_X + i * BAR_STEP, (EXPANDED[1] - h) / 2, BAR_W, h), BAR_W / 2, BAR_W / 2)

    def closeEvent(self, event):
        for timer in (self._spring, self._level, self._outside):
            timer.stop()
        self._collapse.stop()
        if self.panel is not None:
            self.panel.shutdown()
        super().closeEvent(event)


class StatusFollower:
    """Polls status.json (its stamp only, cheap) and drives the island; quits when the parent dies."""

    def __init__(self, island: DynamicIsland, parent_pid: int = 0, path=None):
        self.island = island
        self.parent_pid = parent_pid
        self.path = path or runtime_file("status.json")
        self._stamp = None
        self._seen = 0  # newest message id
        self._pending = []
        self.timer = QTimer(island, interval=POLL_MS, timeout=self.poll)

    def poll(self) -> None:
        if self.parent_pid and not psutil.pid_exists(self.parent_pid):
            logger.info("Ultron exited; closing the Dynamic Island")
            self.timer.stop()
            QApplication.quit()
            return
        try:
            info = self.path.stat()
            stamp = info.st_mtime_ns, info.st_ino  # every write makes a new file, but two can get the same time
            if stamp == self._stamp:
                return
            status = json.loads(self.path.read_text(encoding="utf-8"))
            self._stamp = stamp
        except (OSError, ValueError) as err:  # missing or mid-write: try again next tick
            logger.debug("Dynamic Island could not read status: %s", err)
            return
        self.apply(status)

    def apply(self, status: dict) -> None:
        pending = status.get("pending_approvals") or []
        for question in dict.fromkeys(pending + self._pending):
            if pending.count(question) > self._pending.count(question):
                self.island.notify(question)
            elif question not in pending:
                self.island.withdraw(question)
        self._pending = pending
        for message in status.get("messages") or []:
            if message["id"] > self._seen:
                self._seen = message["id"]
                self.island.notify(message["text"], reply=not message["alert"])
        self.island.set_listening(status.get("phase") == "listening")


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
