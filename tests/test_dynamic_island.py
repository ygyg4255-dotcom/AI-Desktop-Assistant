"""Dynamic Island overlay: slim idle bar, waveform + Settings, message text and height, no colors, click rules, status wiring."""
import json
import math
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QPropertyAnimation, QRect, QRectF, Qt
from PySide6.QtGui import QEnterEvent, QImage, QMouseEvent, QTextDocument, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

import main
from src.agent.approvals import ApprovalManager
from src.agent.executor import AgentExecutor
from src.agent.memory import ConversationMemory
from src.agent.tools import ToolResult
from src.services import hud_status
from src.services.reminder_service import Reminder
from src.services.service_health import PHASES
from src.ui import dynamic_island as di

SLIM, OPEN, WINDOW = (196, 10), (326, 36), (336, 36)  # the bar at rest, and what a click opens when there is no message, the window


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    if not isinstance(app, QApplication):
        pytest.skip("a non-widget Qt application already exists")
    return app


@pytest.fixture
def island(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("ALTRON_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ALTRON_HUD_TOKEN", raising=False)  # no HUD server to ask for the mic level
    monkeypatch.setattr("src.ui.island_panel.spawn_popup", lambda: (_ for _ in ()).throw(OSError("no real popup in tests")))
    mouse = SimpleNamespace(should_dismiss=lambda: False)  # never the real mouse
    monkeypatch.setattr(di, "OutsideClickWatcher", lambda *a: mouse)
    w = di.DynamicIsland()
    w.mouse = mouse
    yield w
    w.close()
    w.deleteLater()


@pytest.fixture
def ultron(island, tmp_path, monkeypatch):
    """The real status.json writer on one side, the island's reader on the other."""
    monkeypatch.setattr(hud_status, "STATUS_FILE", tmp_path / "status.json")
    hud_status.init_hud_status()
    follower = di.StatusFollower(island, path=hud_status.STATUS_FILE)
    follower.poll()
    return follower


@pytest.fixture
def executor(tmp_path):
    approvals = ApprovalManager()
    approvals.add_listener(main.make_approval_listener([None]))
    ex = AgentExecutor(ai_client=mock.MagicMock(), database=None, approvals=approvals,
                       memory=ConversationMemory(memory_file=tmp_path / "memory.json"))
    ex._origin = "hud"
    return ex


def click(island, button=Qt.LeftButton, kind=QEvent.MouseButtonPress):
    """A press on the island itself, away from the Settings button."""
    pos = QPointF(60, 5)
    QApplication.sendEvent(island, QMouseEvent(kind, pos, pos, button, button, Qt.NoModifier))


def wheel_down(island, notches):
    pos = QPointF(60, 60)
    QApplication.sendEvent(island, QWheelEvent(pos, pos, QPoint(), QPoint(0, -120 * notches), Qt.NoButton,
                                               Qt.NoModifier, Qt.NoScrollPhase, False))


def frame(island):
    """One spring frame, 16 ms later."""
    island._spring_t -= 0.016
    island._spring_tick()


def settle(island):
    """Run the expand, resize or collapse animation to its end."""
    for _ in range(400):
        if not island._spring.isActive():
            break
        frame(island)
    assert not island._spring.isActive()
    if island._collapse.state() == QPropertyAnimation.Running:
        island._collapse.setCurrentTime(island._collapse.duration())


def size(island):
    return island.island_rect().size().toTuple()


def shown(island):
    return island._doc.toPlainText()


def light(island, rect=None):
    """(x, y) of the pixels clearly lighter than the black surface, in ``rect`` or on the whole island."""
    img = island.grab().toImage()
    r = (rect or island.island_rect()).toAlignedRect()
    points = ((x, y) for y in range(r.top(), r.bottom() + 1) for x in range(r.left(), r.right() + 1))
    return [(x, y) for x, y in points if max((c := img.pixelColor(x, y)).getRgb()[:3]) * c.alphaF() > 60]


def text_pixels(island):
    """The light pixels under the waveform and the Settings button."""
    return light(island, island.island_rect().adjusted(0, 30, 0, 0))


def bars(island):
    """(left, right, height) in pixels of every painted waveform bar."""
    points = light(island, QRectF(0, 0, island.settings.x(), OPEN[1]))
    height = {x: len([p for p in points if p[0] == x]) for x, _ in points}
    lefts = sorted(x for x in height if x - 1 not in height)
    rights = sorted(x for x in height if x + 1 not in height)
    return [(a, b, max(height[x] for x in range(a, b + 1))) for a, b in zip(lefts, rights)]


def rgb(image):
    kept = image.convertToFormat(QImage.Format_RGBA8888_Premultiplied)  # must outlive constBits()
    px = bytes(kept.constBits())
    return list(zip(px[0::4], px[1::4], px[2::4]))


def colored(image):
    return [c for c in rgb(image) if not c[0] == c[1] == c[2]]


# ---- geometry and surface ----------------------------------------------------------------------

@pytest.mark.parametrize("screen,size,expected", [
    (QRect(0, 0, 1920, 1080), SLIM, QRect(862, 0, 196, 10)),
    (QRect(0, 0, 1536, 864), SLIM, QRect(670, 0, 196, 10)),  # 2560x1440 @ 166% scale (logical px)
    (QRect(-1920, 0, 1920, 1080), SLIM, QRect(-1058, 0, 196, 10)),  # primary left of origin
])
def test_notch_is_centered_and_flush_top(screen, size, expected):
    rect = di.notch_rect(screen, size)
    assert rect == expected
    assert rect.y() == screen.y()


def test_initial_geometry_flush_top_center(island):
    screen = island._screen.geometry()
    g = island.geometry()
    assert g.y() == screen.y() and g.size().toTuple() == WINDOW
    assert size(island) == SLIM
    assert abs((g.x() + g.width() / 2) - (screen.x() + screen.width() / 2)) <= 1


def test_idle_is_a_slim_black_bar_without_eyes(island):
    r = island.island_rect()
    assert r.top() == 0 and r.height() <= 12 and r.width() >= 8 * r.height()  # docked to the top edge
    assert light(island) == []  # plain black: no eyes, dots, waveform, button or text
    assert not island.settings.isVisibleTo(island)
    assert island.mask().boundingRect().size().toTuple() == SLIM  # clicks beside the bar fall through


@pytest.mark.parametrize("opened,expected", [(False, SLIM), (True, OPEN)])
def test_both_ends_are_painted_and_clicks_beside_them_fall_through(island, opened, expected):
    if opened:
        click(island)
        settle(island)
    width, height = expected
    left = (WINDOW[0] - width) // 2
    assert left > 0 and island.mask().boundingRect() == QRect(left, 0, width, height)
    row = [island.grab().toImage().pixelColor(x, 1).alpha() for x in range(WINDOW[0])]
    assert min(row[left + 1:left + width - 1]) == 255 and not any(row[:left] + row[left + width:])


def test_surface_is_the_same_near_black_in_every_state(island):
    for open_it in (lambda: None, lambda: click(island), lambda: island.notify("Opened Notepad.")):
        open_it()
        settle(island)
        assert island.grab().toImage().pixelColor(130, 3).name() == "#0a0a0a"


@pytest.mark.parametrize("message", [None, "Opened Notepad."])
def test_no_phase_ever_colors_the_island(island, ultron, message):
    """No green "done", blue "listening", amber alert or red error: the island is black, gray and white only."""
    if message:
        hud_status.push_hud_toast(message)
    for phase in (*PHASES, "thinking", "idle"):  # the last step is a finished turn
        hud_status.update_hud_status(phase=phase)
        ultron.poll()
        settle(island)
        QTest.qWait(70)  # long enough for a fading tint to show
        assert not colored(island.grab().toImage()), phase
        assert size(island)[0] == (OPEN if message else SLIM)[0], phase  # and working never opens it


def test_text_is_gray_in_real_windows_rendering(tmp_path):
    """Ultron's replies start with a green check mark, and Windows gives letters colored edges.
    The platform used by the other tests draws neither, so this one paints (without showing a window) on the real one."""
    picture = tmp_path / "island.png"
    code = """if True:
        import sys
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from src.ui.dynamic_island import DynamicIsland
        island = DynamicIsland()
        island.notify("\\u2705 Successfully opened Notepad. \\u274c")
        while island._spring.isActive():
            island._spring_t -= 0.016
            island._spring_tick()
        island.grab().save(sys.argv[1])
    """
    subprocess.run([sys.executable, "-c", code, str(picture)], check=True, timeout=60, cwd=os.path.dirname(main.__file__),
                   env={**os.environ, "QT_QPA_PLATFORM": "windows", "ALTRON_DATA_DIR": str(tmp_path)})
    image = QImage(str(picture))
    text = image.copy(0, image.height() // 2, image.width(), image.height() // 2)
    assert len({c for c in rgb(text) if min(c) > 60}) > 5  # there are letters to look at
    assert not colored(image)


def test_larger_letters_are_not_clipped_in_real_windows_rendering(tmp_path):
    """High marks and low tails reach a little out of their lines: with more room around them the picture stays the same."""
    code = """if True:
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from src.ui import dynamic_island as di
        def painted(text):
            island = di.DynamicIsland()
            island.notify(text)
            while island._spring.isActive():
                island._spring_t -= 0.016
                island._spring_tick()
            return island.grab().toImage()
        texts = "Opened (jgqpy) \\u00c5|", "\\u062c \\u0631 \\u064a \\u0642 \\u0625\\u0644\\u0649 \\u0623\\u0622"
        normal = [painted(text) for text in texts]
        di.INK = 8
        print([painted(text) == image for text, image in zip(texts, normal)], normal[0] != normal[1])
    """
    out = subprocess.run([sys.executable, "-c", code], check=True, timeout=60, cwd=os.path.dirname(main.__file__),
                         capture_output=True, text=True,
                         env={**os.environ, "QT_QPA_PLATFORM": "windows", "ALTRON_DATA_DIR": str(tmp_path),  # 125% everywhere
                              "QT_ENABLE_HIGHDPI_SCALING": "0", "QT_SCALE_FACTOR": "1.25", "QT_FONT_DPI": "96"}).stdout
    assert out.split("\n")[0] == "[True, True] True"


# ---- expanded island -------------------------------------------------------------------------

def test_expanded_has_a_waveform_and_a_settings_button(island):
    click(island)
    settle(island)
    button = QRectF(island.settings.geometry())
    assert size(island) == OPEN
    assert island.settings.isVisibleTo(island) and island.settings.accessibleName() == "Settings"
    assert island.island_rect().contains(button) and len(light(island, button)) > 40
    assert len(bars(island)) == 4


def test_waveform_is_four_short_bars_on_the_left_opposite_the_gear(island):
    click(island)
    settle(island)
    for _ in range(4):
        island.push_level(5.0)  # as loud as it gets
    painted = bars(island)
    assert len(painted) == 4
    left, right = painted[0][0], painted[-1][1]
    gear = max(x for x, _ in light(island, QRectF(island.settings.geometry())))
    edge = island.island_rect()
    assert abs((left - edge.left()) - (edge.right() - gear - 1)) <= 1  # the same space on both sides
    rows = [y for _, y in light(island, QRectF(0, 0, island.settings.x(), OPEN[1]))]
    assert min(rows) + max(rows) + 1 == OPEN[1] and max(rows) < di.TEXT_Y  # centered, clear of the message
    assert right - left < 24 and all(b[0] - a[1] <= 3 for a, b in zip(painted, painted[1:]))
    assert all(10 < h < OPEN[1] / 2 for *_, h in painted)


def test_each_bar_is_as_tall_as_its_sample_is_loud(island):
    click(island)
    settle(island)
    silent = [h for *_, h in bars(island)]
    assert len(set(silent)) == 1 and silent[0] <= 4  # muted, or Ultron speaks: flat
    for rms in (0.0, 0.01, 0.05, 5.0):
        island.push_level(rms)
    heights = [h for *_, h in bars(island)]
    assert heights[0] == silent[0] and heights == sorted(set(heights))


def test_a_message_keeps_the_waveform_and_the_settings_button(island):
    click(island)
    settle(island)
    header = QRectF(0, 0, WINDOW[0], 30)
    without = light(island, header)
    island.notify("Opened Notepad.")
    settle(island)
    assert light(island, header) == without != []


def test_waveform_keeps_the_newest_levels_on_the_right(island):
    for rms in (0.0, 0.15, 5.0):
        island.push_level(rms)
    assert list(island._levels)[-3:] == [0.0, pytest.approx(math.sqrt(0.9)), 1.0]
    assert len(island._levels) == di.BARS


def test_waveform_follows_the_real_level_endpoint(island, monkeypatch):
    """Island and HUD server together: path, token, Host check and JSON shape."""
    import ui_server
    from werkzeug.serving import make_server
    server = make_server("127.0.0.1", 0, ui_server.flask_app, threaded=True)
    monkeypatch.setattr(ui_server, "_HUD_PORT", server.server_port)
    monkeypatch.setattr(ui_server, "get_mic_level", lambda: 0.15)
    monkeypatch.setenv("ALTRON_HUD_PORT", str(server.server_port))
    monkeypatch.setenv("ALTRON_HUD_TOKEN", ui_server._HUD_TOKEN)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def wait_until(done):
        end = time.monotonic() + 8
        while not done():
            assert time.monotonic() < end, "timed out"
            QTest.qWait(10)
    try:
        click(island)
        wait_until(lambda: island._levels[-1] > 0.9)
    finally:
        server.shutdown()
        server.server_close()
    wait_until(lambda: island._levels[-1] == 0)  # server gone: a flat line, never a frozen or invented one


def test_nothing_runs_while_idle_and_polling_stops_with_the_collapse(island):
    timers = (island._spring, island._level, island._outside)
    assert not any(t.isActive() for t in timers)
    click(island)
    assert island._level.isActive() and island._outside.isActive()
    click(island)
    assert not island._level.isActive() and not island._outside.isActive()


# ---- message text and height -------------------------------------------------------------------

def test_island_grows_down_to_fit_the_message_and_never_sideways(island):
    last = OPEN[1]
    for text in ("Done.", "word " * 40, "word " * 120):
        island.notify(text)
        settle(island)
        width, height = size(island)
        assert width == OPEN[0] and height > last + 10
        assert island.geometry().height() == math.ceil(height)  # the window ends where the island ends
        assert island.mask().boundingRect().height() == math.ceil(height)
        last = height
        click(island)
        settle(island)
        assert size(island) == SLIM and island.geometry().height() == OPEN[1]


def test_larger_letters_do_not_make_the_island_taller(island):
    """2 pt over the system font, in the height that text of 1 pt over it takes."""
    font = island.font()
    base = font.pointSizeF()
    assert island._doc.defaultFont().pointSizeF() == base + 2
    font.setPointSizeF(base + 1)
    smaller = QTextDocument()
    smaller.setDefaultFont(font)
    smaller.setDocumentMargin(0)
    for lines in (1, 2, 5):
        text = "\n".join(["Done."] * lines)
        smaller.setPlainText(text)
        island.notify(text, reply=True)
        settle(island)
        assert size(island)[1] == 36 + smaller.size().height() + 16


@pytest.mark.parametrize("length", [30, 400])
def test_every_character_is_painted(island, length):
    """Nothing cut off or replaced by "...", even without a single space to wrap at (a long path)."""
    island.notify("x")
    settle(island)
    one = len(text_pixels(island))
    click(island)
    island.notify("x" * length)
    settle(island)
    assert one > 0 and len(text_pixels(island)) == pytest.approx(length * one, rel=0.1)


def test_text_keeps_clear_of_the_island_edges(island):
    island.notify("x" * 400)
    settle(island)
    xs, ys = zip(*text_pixels(island))
    assert 5 + 12 <= min(xs) and max(xs) <= 331 - 12 and max(ys) <= size(island)[1] - 12


def test_arabic_starts_at_the_right_edge_and_english_at_the_left(island):
    def columns(text):
        island.notify(text, reply=True)
        settle(island)
        return [x for x, _ in text_pixels(island)]
    assert max(columns("ok")) < WINDOW[0] / 2 < min(columns("تم"))


def test_a_new_message_resizes_an_open_island_smoothly(island):
    """Taller or shorter: no jump, no closing in between, and the button stays usable."""
    click(island)
    settle(island)
    for text in ("word " * 60, "Done."):
        heights = [size(island)[1]]
        island.notify(text, reply=True)
        while island._spring.isActive():
            frame(island)
            heights.append(size(island)[1])
            assert size(island)[0] == OPEN[0] and island.settings.isVisibleTo(island)
        steps = [abs(b - a) for a, b in zip(heights, heights[1:])]
        assert max(steps) < abs(heights[-1] - heights[0]) / 4 and abs(heights[-1] - heights[0]) > 50


def test_the_window_never_resizes_while_the_island_moves(island):
    """Resizing a translucent window on every frame flickers: it grows before the motion and shrinks after it."""
    def window_heights():
        seen = [island.height()]
        while island._spring.isActive():
            frame(island)
            seen.append(island.height())
        return seen
    island.notify("word " * 60, reply=True)
    tall = window_heights()
    assert len(set(tall)) == 1 and tall[0] == math.ceil(size(island)[1])
    island.notify("Done.", reply=True)
    *moving, after = window_heights()
    assert set(moving) == {tall[0]} and after == math.ceil(size(island)[1]) < tall[0]
    click(island)
    for t in range(0, di.COLLAPSE_MS, 20):
        island._collapse.setCurrentTime(t)
        assert island.height() == after
    settle(island)
    assert island.height() == OPEN[1]


def test_a_message_taller_than_the_screen_scrolls_to_its_end(island):
    def widest_line():
        rows = [y for _, y in text_pixels(island)]
        return max(rows.count(y) for y in set(rows))
    screen = island._screen.geometry()
    island.notify("x\n" * 200 + "x" * 12)  # only the last line is wide
    settle(island)
    assert size(island)[1] <= 0.9 * screen.height() and screen.contains(island.geometry())
    start, picture = widest_line(), text_pixels(island)
    wheel_down(island, 1000)
    assert widest_line() > 4 * start
    end = text_pixels(island)
    wheel_down(island, 5)
    assert text_pixels(island) == end  # it stops at the last line
    wheel_down(island, -1000)
    assert text_pixels(island) == picture


def test_the_wheel_does_nothing_when_the_message_fits(island):
    island.notify("word " * 40)
    settle(island)
    before = text_pixels(island)
    wheel_down(island, 3)
    assert text_pixels(island) == before


def test_a_smaller_screen_still_holds_the_message(island):
    island.notify("word " * 120)
    settle(island)
    small = QRect(0, 0, 640, 300)
    island._screen.geometryChanged.disconnect(island.recenter)
    island._screen = mock.Mock(geometry=lambda: small)
    island.recenter()
    settle(island)
    assert small.contains(island.geometry()) and size(island)[1] <= 270 and island.geometry().center().x() in (319, 320)


# ---- click rules and message persistence --------------------------------------------------------

def test_click_expands_and_the_next_click_collapses(island):
    for expanded in (True, False, True):
        click(island)
        assert island._expanded is expanded


def test_double_click_counts_as_one_click(island):
    click(island)
    click(island, kind=QEvent.MouseButtonDblClick)  # Windows sends press, release, double-click
    assert island._expanded


def test_hover_and_right_click_do_nothing(island):
    pos = QPointF(60, 5)
    QApplication.sendEvent(island, QEnterEvent(pos, pos, pos))
    click(island, Qt.RightButton)
    assert not island._expanded


def test_click_elsewhere_collapses_an_island_without_a_message(island):
    click(island)
    island._outside.timeout.emit()
    assert island._expanded  # nothing was pressed
    island.mouse.should_dismiss = lambda: True
    island._outside.timeout.emit()
    assert not island._expanded and not island._outside.isActive()


def _reminder():
    main.make_reminder_handler(SimpleNamespace(is_enabled=True, is_muted=False, speak=lambda t: None), lambda t: None,
                               lambda: None, lambda *a: None, run_async=False)(Reminder("a1", "stretch", time.time(), time.time()))


MESSAGES = {
    "alert": (lambda: hud_status.push_hud_toast("Battery at 15%"), "Battery at 15%"),
    "reminder": (_reminder, "Reminder: stretch"),
    "approval": (lambda: hud_status.update_hud_status(pending_approvals=["Delete a.txt?"]), "Delete a.txt?"),
    "reply": (lambda: hud_status.update_hud_status(state="Idle", log_entry="Ultron: Opened Notepad."), "Opened Notepad."),
}


@pytest.mark.parametrize("kind", MESSAGES)
@pytest.mark.parametrize("opened_before", [False, True])
def test_message_stays_until_the_island_is_clicked(island, ultron, kind, opened_before):
    if opened_before:
        click(island)
    send, text = MESSAGES[kind]
    send()
    ultron.poll()
    settle(island)
    height = size(island)[1]
    island.mouse.should_dismiss = lambda: True
    QTest.qWait(80)  # long enough for a click elsewhere to be noticed
    for phase in ("listening", "thinking", "error", "idle"):
        hud_status.update_hud_status(phase=phase)
        ultron.poll()
        settle(island)
        assert shown(island) == text and size(island) == (OPEN[0], height) and height > OPEN[1], phase
    assert not island._spring.isActive() and not island._outside.isActive()  # no timer will close it
    click(island)
    hud_status.update_hud_status(phase="listening")
    ultron.poll()
    settle(island)
    assert size(island) == SLIM  # read: it does not open by itself again


@pytest.mark.parametrize("kind", MESSAGES)
def test_a_read_message_is_still_there_when_the_island_is_opened_again(island, ultron, kind):
    send, text = MESSAGES[kind]
    send()
    ultron.poll()
    settle(island)
    full, picture = size(island), text_pixels(island)

    def click_elsewhere():
        island.mouse.should_dismiss = lambda: True
        island._outside.timeout.emit()
        island.mouse.should_dismiss = lambda: False
    for hide in (lambda: click(island), click_elsewhere, lambda: click(island)):
        hide()
        ultron.poll()
        settle(island)
        assert size(island) == SLIM and light(island) == []
        assert not any(t.isActive() for t in (island._spring, island._level, island._outside))
        click(island)
        settle(island)
        assert shown(island) == island.accessibleName() == text
        assert size(island) == full and text_pixels(island) == picture


@pytest.mark.parametrize("opened_again", [False, True])
@pytest.mark.parametrize("reply", [False, True])
def test_only_a_newer_message_replaces_a_read_one(island, opened_again, reply):
    island.notify("Battery at 15%")
    island.notify("It is 5 PM.", reply=True)
    click(island)
    if opened_again:
        click(island)
        assert shown(island) == "Battery at 15%\n\nIt is 5 PM."
    island.notify("Opened Notepad.", reply=reply)
    assert island._expanded and shown(island) == "Opened Notepad."


def test_a_read_approval_is_gone_once_it_is_answered(island, ultron, executor):
    question, answer = _ask(executor, ultron, "a.txt")
    click(island)
    click(island)
    assert shown(island) == question
    click(island)
    answer()
    assert not island._expanded
    click(island)
    settle(island)
    assert shown(island) == "" and size(island) == OPEN


def test_unread_message_costs_nothing_until_someone_speaks(island, monkeypatch):
    """It may wait for hours, e.g. a low battery alert."""
    monkeypatch.setenv("ALTRON_HUD_TOKEN", "t")
    asked = []
    reply = SimpleNamespace(readAll=lambda: SimpleNamespace(data=lambda: b'{"level": 0.1}'), deleteLater=lambda: None)
    island._net = SimpleNamespace(get=lambda request: (asked.append(request), island._on_level(reply)))  # answers at once
    click(island)
    QTest.qWait(250)
    assert asked and island._levels[-1] > 0
    island.notify("Battery at 15%")
    settle(island)
    QTest.qWait(150)  # a sample that was already on its way may finish
    asked.clear()
    QTest.qWait(250)
    assert not asked and not any(t.isActive() for t in (island._spring, island._level, island._outside))
    island.set_listening(True)
    QTest.qWait(250)
    assert asked and island._levels[-1] > 0
    island.set_listening(False)
    QTest.qWait(150)
    assert max(island._levels) == 0  # no frozen bars


def test_a_message_comes_in_front_of_the_open_hud(island):
    """The HUD popup was opened later, so it lies on top of the place where the island grows."""
    class Watch(QObject):
        raised = 0

        def eventFilter(self, _obj, event):
            self.raised += event.type() == QEvent.ZOrderChange
            return False
    watch = Watch()
    island.installEventFilter(watch)
    click(island)
    assert not watch.raised  # opening it is no reason to cover anything
    island.notify("Battery at 15%")
    assert watch.raised


def test_screen_readers_get_the_unread_text_and_nothing_older(island):
    island.notify("Battery at 15%")
    assert island.accessibleName() == "Battery at 15%"
    click(island)
    assert island.accessibleName() == ""


def test_a_new_reply_replaces_the_last_one_but_no_alert_is_lost(island, ultron):
    hud_status.update_hud_status(log_entry="Ultron: It is 5 PM.")
    hud_status.push_hud_toast("Battery at 15%")
    hud_status.push_hud_toast("Drink water")  # both within one poll
    ultron.poll()
    assert shown(island).split("\n\n") == ["Battery at 15%", "Drink water", "It is 5 PM."]
    hud_status.update_hud_status(state="Thinking", log_entry="User: open notepad")
    hud_status.update_hud_status(state="Idle", log_entry="Ultron: Opened Notepad.")
    ultron.poll()
    assert shown(island).split("\n\n") == ["Battery at 15%", "Drink water", "Opened Notepad."]


# ---- status.json -> island -------------------------------------------------------------------

def test_alert_text_is_complete_although_the_hud_toast_is_cut(island, ultron):
    text = "word " * 100 + "the end"
    hud_status.push_hud_toast(text)
    ultron.poll()
    assert shown(island) == text


def test_two_writes_in_one_clock_tick_are_both_seen(island, ultron):
    """Windows gives them the same timestamp, and the file may not change again for a long time."""
    for text in ("Battery at 15%", "Drink water"):
        hud_status.push_hud_toast(text)
        os.utime(hud_status.STATUS_FILE, ns=(1, 1))
        ultron.poll()
    assert shown(island).split("\n\n") == ["Battery at 15%", "Drink water"]


def test_the_same_alert_is_shown_again_after_it_was_read(island, ultron):
    """The chat feed merges a repeated line, e.g. an hourly reminder."""
    for _ in range(2):
        hud_status.push_hud_toast("Drink water")
        ultron.poll()
        assert island._expanded and shown(island) == "Drink water"
        click(island)
        ultron.poll()
        assert not island._expanded


def test_an_alert_from_before_the_island_started_is_shown(island, tmp_path, monkeypatch):
    """main.py starts the island last: a configuration error or an overdue reminder is already waiting."""
    monkeypatch.setattr(hud_status, "STATUS_FILE", tmp_path / "status.json")
    hud_status.push_hud_toast("from the last launch")
    hud_status.init_hud_status()
    hud_status.push_hud_toast("No API key")
    di.StatusFollower(island, path=hud_status.STATUS_FILE).poll()
    assert shown(island) == "No API key"


def test_clearing_the_hud_chat_does_not_silence_the_island(island, ultron):
    hud_status.push_hud_toast("one")
    ultron.poll()
    click(island)
    hud_status.clear_hud_logs()
    ultron.poll()
    hud_status.push_hud_toast("two")
    ultron.poll()
    assert shown(island) == "two"


def test_only_what_ultron_says_is_a_message(island, ultron):
    for entry in ("User: hi", "Voice: hi", "Telegram: hi", "Approval approved: file_delete", "Ultron:"):
        hud_status.update_hud_status(state="Thinking", log_entry=entry)
        hud_status.update_hud_status(state="Idle")
        ultron.poll()
        assert not island._expanded, entry


def _ask(executor, ultron, path, said="delete it"):
    """A turn that needs approval, as the executor and main.py report it. Returns its reply and a way to answer it."""
    reply = executor._request_approval("file_delete", {"path": path}, ToolResult(
        success=False, output=None, error="", requires_permission=True, permission_message=f"Delete {path}"), said)
    ultron.poll()  # the island may look before the turn has ended
    hud_status.update_hud_status(state="Idle", log_entry=f"Ultron: {reply}")
    ultron.poll()
    request = executor.approvals.list_pending()[-1]["id"]
    return reply, lambda: (executor.approvals.cancel(request, "hud"), ultron.poll())


@pytest.mark.parametrize("said,words", [("delete a.txt", "Waiting for your approval"), ("احذف a.txt", "بانتظار موافقتك")])
def test_approval_shows_its_question_once_until_it_is_answered(island, ultron, executor, said, words):
    reply, answer = _ask(executor, ultron, "a.txt", said)
    assert words in reply and "a.txt" in reply
    assert shown(island) == reply
    answer()  # in the HUD or in Telegram
    assert not island._expanded


def test_an_approval_outlives_later_replies(island, ultron, executor):
    question, answer = _ask(executor, ultron, "a.txt")
    hud_status.update_hud_status(state="Idle", log_entry="Ultron: It is 5 PM.")
    ultron.poll()
    assert shown(island).split("\n\n") == [question, "It is 5 PM."]
    answer()
    assert shown(island) == "It is 5 PM."


def test_a_read_approval_stays_closed_and_a_new_one_opens(island, ultron, executor):
    first, answer_first = _ask(executor, ultron, "a.txt")
    click(island)
    hud_status.update_hud_status(phase="idle")
    ultron.poll()
    assert not island._expanded  # seen, although it is still pending
    again, answer_again = _ask(executor, ultron, "a.txt")
    assert again == first and shown(island) == again  # the same question again is a new request
    answer_first()
    assert shown(island) == again  # one is still waiting
    answer_again()
    assert not island._expanded


@pytest.mark.parametrize("said,words", [("open notepad", "went wrong"), ("افتح المفكرة", "خطأ")])
def test_a_crashed_turn_says_so_without_the_raw_error(island, ultron, executor, monkeypatch, said, words):
    monkeypatch.setattr(executor, "_process_unlocked", mock.Mock(side_effect=RuntimeError("boom C:/private")))
    with pytest.raises(RuntimeError):
        executor._process_sync(said)
    hud_status.update_hud_status(state="Idle")  # main.py, a few milliseconds later
    ultron.poll()
    assert words in shown(island) and "boom" not in shown(island)


def test_alt_r_leaves_the_bar_slim_and_black(island, ultron):
    """Alt+R only arms the microphone and reports "Listening": it neither expands the island nor opens the HUD."""
    hud_status.update_hud_status(state="Listening")
    ultron.poll()
    settle(island)
    assert size(island) == SLIM and light(island) == [] and island.panel is None


# ---- motion ------------------------------------------------------------------------------------

def test_spring_converges_with_small_overshoot_and_is_stable():
    x, v, peak = 0.0, 0.0, 0.0
    for _ in range(60):
        x, v = di.spring_step(x, v, 1.0, 0.016)
        peak = max(peak, x)
    assert di.spring_at_rest(x, v, 1.0) and 1.0 < peak < 1.2
    x, v = di.spring_step(0.0, 0.0, 1.0, 1.0)  # a stalled frame must not blow up
    assert math.isfinite(x) and abs(x) < 2
    assert di.spring_step(0.0, 0.0, 1.0, 0.0) == (0.0, 0.0)


def test_spring_is_substep_independent():
    a = di.spring_step(0.0, 0.0, 1.0, 4 / 240)
    b = (0.0, 0.0)
    for _ in range(4):
        b = di.spring_step(*b, 1.0, 1 / 240)
    assert a == pytest.approx(b)


def test_spring_rest_thresholds():
    assert di.spring_at_rest(0.995, 0.04, 1.0)
    assert not di.spring_at_rest(0.98, 0.0, 1.0) and not di.spring_at_rest(1.0, 0.06, 1.0)


def test_spring_timer_stops_when_settled_and_mask_matches(island, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(di.time, "monotonic", lambda: clock[0])
    island.notify("word " * 60)
    assert island._spring.isActive()
    for _ in range(120):
        clock[0] += 0.016
        island._spring_tick()
    assert not island._spring.isActive() and island._p == 1.0
    assert island.mask().boundingRect().size() == island.island_rect().toAlignedRect().size()


@pytest.mark.parametrize("opened_before", [False, True])
def test_a_long_message_has_stopped_moving_after_a_second(island, opened_before):
    """Until then the window also takes the clicks right beside the island."""
    if opened_before:
        click(island)
        settle(island)
    island.notify("word " * 120)
    for _ in range(62):
        frame(island)
    assert not island._spring.isActive() and island.mask().boundingRect().width() == OPEN[0]


def test_collapse_uses_bezier_without_overshoot_and_ends_compact(island):
    island.notify("word " * 60)
    settle(island)
    click(island)
    assert not island._expanded and not island._spring.isActive()
    anim = island._collapse
    assert anim.easingCurve().type() == di.QEasingCurve.BezierSpline and anim.duration() == di.COLLAPSE_MS
    vals = []
    for t in range(0, di.COLLAPSE_MS + 1, 20):
        anim.setCurrentTime(t)
        vals.append(size(island))
    assert vals == sorted(vals, reverse=True) and vals[0][1] > 100 and vals[-1] == SLIM
    assert island.mask().boundingRect().size().toTuple() == SLIM


def test_the_text_fades_with_the_island_when_it_is_read(island):
    island.notify("word " * 60)
    settle(island)
    click(island)
    island._collapse.setCurrentTime(20)
    assert len(text_pixels(island)) > 100  # not blanked at once


def test_expanding_again_cancels_the_collapse_without_a_jump(island):
    island.notify("word " * 60)
    settle(island)
    click(island)
    island._collapse.setCurrentTime(170)
    before = size(island)[1]
    island.notify("Done.")
    assert island._collapse.state() != QPropertyAnimation.Running and island._spring.isActive()
    assert size(island)[1] == pytest.approx(before)
    settle(island)
    assert size(island)[0] == OPEN[0] and size(island)[1] < 110


def test_island_rect_stays_centered_flush_top_within_the_window(island):
    island.notify("word " * 60)
    for p in (0.0, 0.3, 1.0, 1.15):
        island._p = p
        r = island.island_rect()
        assert r.top() == 0 and r.width() <= island.width() and r.height() <= island.height()
        assert r.center().x() == pytest.approx(island.width() / 2)


def test_close_stops_all_timers(island):
    timers = (island._spring, island._level, island._outside)
    click(island)
    assert all(t.isActive() for t in timers)
    island.close()
    assert not any(t.isActive() for t in timers)


# ---- follower and launch -------------------------------------------------------------------------

def test_follower_skips_unchanged_and_bad_files(island, tmp_path):
    status = tmp_path / "status.json"
    f = di.StatusFollower(island, path=status)
    f.poll()  # missing file: no crash
    status.write_text("{not json", encoding="utf-8")
    f.poll()
    assert f._stamp is None
    status.write_text(json.dumps({"phase": "listening"}), encoding="utf-8")
    f.poll()
    assert island._listening
    island.set_listening(False)
    f.poll()  # unchanged file: not re-applied
    assert not island._listening


def test_follower_quits_when_parent_dies(island, monkeypatch):
    quits = []
    monkeypatch.setattr(di.psutil, "pid_exists", lambda pid: False)
    monkeypatch.setattr(di.QApplication, "quit", lambda: quits.append(1))
    f = di.StatusFollower(island, parent_pid=999999)
    f.timer.start()
    f.poll()
    assert quits and not f.timer.isActive()


def test_disabled_flag_never_spawns(monkeypatch):
    spawned = []
    monkeypatch.setattr(main, "get_config_value", lambda *k, default=None: "false")
    monkeypatch.setattr(main.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    assert main.start_dynamic_island() is None and not spawned
    main.stop_dynamic_island(None)  # no-op


def test_enabled_spawns_island_child_with_parent_pid(monkeypatch):
    calls = []
    monkeypatch.setattr(main, "get_config_value", lambda *k, default=None: default)
    monkeypatch.setattr(main.subprocess, "Popen", lambda args, **k: calls.append(args) or "proc")
    assert main.start_dynamic_island() == "proc"
    args = calls[0]
    assert args[0] == main.sys.executable and args[-2:] == ["--island", str(os.getpid())]
    assert args[1].endswith("main.py")


def test_spawn_failure_is_logged_not_raised(monkeypatch, caplog):
    def boom(*a, **k):
        raise OSError("no exe")
    monkeypatch.setattr(main, "get_config_value", lambda *k, default=None: default)
    monkeypatch.setattr(main.subprocess, "Popen", boom)
    assert main.start_dynamic_island() is None
    assert "Dynamic Island did not start" in caplog.text


def test_stop_kills_after_timeout():
    class P:
        killed = False
        def terminate(self): pass
        def wait(self, timeout): raise main.subprocess.TimeoutExpired("x", timeout)
        def kill(self): P.killed = True
    main.stop_dynamic_island(P())
    assert P.killed


def test_island_module_keeps_orchestrator_qt_free():
    from pathlib import Path
    src = Path(main.__file__).read_text(encoding="utf-8")
    assert "--island" in src and "from src.ui.dynamic_island import run_island" in src
