"""Web-HUD popup toggled by the island's Settings button (headless: the WebView2 child is mocked)."""
import io
import json
import os
import queue
import sys
import time
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from src.ui import dynamic_island as di
from src.ui import hud_popup
from src.ui import island_panel as ip


class FakeProc:
    """Stands in for the pywebview child: records stdin lines, lets a test push stdout lines."""

    def __init__(self):
        self.sent, self.killed, self.closed = [], False, False
        self.lines = queue.Queue()
        outer = self

        class In:
            def write(self, s):
                outer.sent.append(json.loads(s))

            def flush(self):
                pass

            def close(self):
                outer.closed = True
        self.stdin = In()
        self.stdout = self._stdout()

    def _stdout(self):
        while (line := self.lines.get()) is not None:
            yield line

    def poll(self):
        return getattr(self, "exit_code", None)

    def wait(self, timeout=None):
        self.lines.put(None)

    def kill(self):
        self.killed = True
        self.lines.put(None)


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    if not isinstance(app, QApplication):
        pytest.skip("a non-widget Qt application already exists")
    return app


@pytest.fixture
def island(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("ALTRON_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ALTRON_HUD_TOKEN", raising=False)
    monkeypatch.setattr(di, "OutsideClickWatcher", lambda *a: SimpleNamespace(should_dismiss=lambda: False))  # no real mouse
    w = di.DynamicIsland()
    w.show()
    w.toggle()  # expanded, animation finished: the Settings button is on screen
    w._spring.stop()
    w.set_progress(1.0)
    w.proc = FakeProc()
    w.panel = ip.HudPopup(w, spawn=lambda: w.proc)
    yield w
    w.close()
    w.deleteLater()


def child_says(island, event, done):
    """Push one stdout line from the child and run the Qt loop until the island has handled it."""
    island.proc.lines.put(json.dumps({"event": event}) + "\n")
    for _ in range(80):
        QApplication.processEvents()  # delivers the reader thread's queued signal
        if done():
            return
        time.sleep(0.025)
    raise AssertionError(f"{event} was not handled")


def click(island, at=None, send=QTest.mouseClick):
    """A real click on the island's window (default: where the Settings button is), so Qt decides what it hits."""
    send(island.windowHandle(), Qt.LeftButton, Qt.NoModifier, at or island.settings.geometry().center())


@pytest.mark.parametrize("anchor,screen,expected", [
    (QRect(830, 0, 260, 54), QRect(0, 0, 1920, 1080), QRect(750, 64, 420, 300)),  # centered, 10px gap
    (QRect(0, 0, 260, 54), QRect(0, 0, 1920, 1080), QRect(0, 64, 420, 300)),  # clamped left
    (QRect(1700, 0, 260, 54), QRect(0, 0, 1920, 1080), QRect(1500, 64, 420, 300)),  # clamped right
    (QRect(830, 0, 260, 54), QRect(0, 0, 1920, 200), QRect(750, 0, 420, 300)),  # too tall: clamped to the top
])
def test_panel_rect_below_and_clamped(anchor, screen, expected):
    assert ip.panel_rect(anchor, (420, 300), screen) == expected


def test_popup_size_is_capped_at_90_percent():
    assert ip.popup_size(QRect(0, 0, 3840, 2160)) == ip.SIZE
    assert ip.popup_size(QRect(0, 0, 1000, 600)) == (900, 540)


def test_settings_button_toggles_popup(island):
    click(island)
    assert island.panel.is_open and island.proc.sent[-1]["cmd"] == "show"
    child_says(island, "shown", lambda: island.panel._shown)
    click(island)
    assert not island.panel.is_open and island.proc.sent[-1] == {"cmd": "hide"}
    click(island)
    assert island.panel.is_open and len(island.proc.sent) == 3  # same child reused: instant reopen


def test_click_while_the_popup_is_still_starting_does_not_cancel_it(island):
    """WebView2 needs seconds on the first open; an impatient second click used to queue a hide right behind the show."""
    click(island)
    click(island)
    assert island.panel.is_open and [m["cmd"] for m in island.proc.sent] == ["show", "show"]
    child_says(island, "shown", lambda: island.panel._shown)
    click(island)
    click(island)
    assert [m["cmd"] for m in island.proc.sent[2:]] == ["hide", "show"]  # closes, then reopens


def test_a_long_message_stays_in_front_of_the_hud(island, monkeypatch):
    """Near the bottom of the screen the HUD has no room left to move down, and it opens on top of everything."""
    raised = []
    monkeypatch.setattr(island, "raise_", lambda: raised.append(island.panel._shown))
    click(island)
    child_says(island, "shown", lambda: island.panel._shown)
    assert raised == [True]  # once the HUD is up, not before


def test_double_click_counts_as_one_click(island):
    click(island)
    island.panel._shown = True  # even when the child confirms before the second press
    QTest.mouseDClick(island.windowHandle(), Qt.LeftButton, Qt.NoModifier, island.settings.geometry().center())
    assert [m["cmd"] for m in island.proc.sent] == ["show", "hide"]  # one toggle for the click, one for the double-click


def test_only_the_settings_button_opens_the_hud(island):
    """Clicking the island, messages, Alt+R (listening) and finished turns never do."""
    for expanded in (False, True, False):
        click(island, QPoint(60, 5))
        assert island._expanded is expanded
    island.set_listening(True)
    island.notify("Battery at 15%")
    island.notify("Opened Notepad.", reply=True)
    click(island, QPoint(60, 60))  # on the text
    assert not island._expanded
    assert island.proc.sent == [] and not island.panel.is_open


def test_settings_click_leaves_the_island_and_its_message_alone(island):
    island.notify("Battery at 15%")
    click(island)
    assert island.panel.is_open and island._expanded and island._doc.toPlainText() == "Battery at 15%"


def test_page_api_exposes_only_dismiss(monkeypatch):
    """pywebview walks every public attribute of js_api on a worker thread: reaching the .NET form hangs the popup."""
    seen = {}
    window = SimpleNamespace(events=SimpleNamespace(closing=[], loaded=[]), native=object(), destroy=lambda: None)
    fake = SimpleNamespace(create_window=lambda *a, **k: seen.update(k) or window, start=lambda **k: None)
    monkeypatch.setitem(sys.modules, "webview", fake)
    monkeypatch.setattr("src.config.log.setup_logging", lambda: None)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    window.events.closing = window.events.loaded = type("Ev", (), {"__iadd__": lambda s, f: s, "wait": lambda s, t: None})()
    hud_popup.run_popup()
    assert [n for n in dir(seen["js_api"]) if not n.startswith("_")] == ["dismiss"]


def test_child_loads_then_places_then_confirms(monkeypatch, capsys):
    api = hud_popup._Api()
    loaded = SimpleNamespace(wait=lambda timeout: print("loaded"))
    api.window = SimpleNamespace(native=object(), destroy=lambda: None, events=SimpleNamespace(loaded=loaded))
    show = json.dumps(dict(cmd="show", x=0, y=0, w=1, h=1)) + "\n"
    monkeypatch.setattr(sys, "stdin", io.StringIO(show))
    monkeypatch.setattr(hud_popup, "_place", lambda *a: print("placed"))
    hud_popup._serve(api)
    assert capsys.readouterr().out.splitlines() == ["loaded", "placed", '{"event": "shown"}']


def test_show_rect_is_below_island_and_on_screen(island):
    island.panel.open_panel()
    msg = island.proc.sent[-1]
    dpr = island.screen().devicePixelRatio()
    screen = island.screen().geometry()
    assert QRect(msg["x"], msg["y"], msg["w"], msg["h"]) == QRect(
        *(round(v * dpr) for v in (lambda r: (r.x(), r.y(), r.width(), r.height()))(island.panel.target())))
    assert screen.contains(island.panel.target())
    assert island.panel.target().y() == island.frameGeometry().bottom() + 1 + ip.GAP


def test_dismissal_from_page_marks_closed_so_next_click_opens(island):
    """Esc / click-away happen inside the page; the child reports `hidden` and the island resyncs."""
    island.panel.open_panel()
    time.sleep(0.1)  # let the reader thread start waiting
    island.proc.lines.put("hidden\n")
    for _ in range(40):
        time.sleep(0.025)
        QApplication.processEvents()  # delivers the reader thread's queued signal
        if not island.panel.is_open:
            break
    assert not island.panel.is_open
    click(island)
    assert island.panel.is_open


def test_settings_button_is_the_only_widget_on_the_island(island):
    island.panel.open_panel()
    assert island.findChildren(QWidget) == [island.settings]


def test_closing_island_shuts_popup_down(island):
    island.panel.open_panel()
    island.close()
    assert island.proc.sent[-1] == {"cmd": "quit"} and island.proc.closed and island.panel._proc is None


def test_spawn_failure_does_not_open(island):
    def boom():
        raise OSError("no")
    island.panel._spawn = boom
    island.panel._proc = None
    island.panel.open_panel()
    assert not island.panel.is_open


def test_hud_url_uses_env_and_token_stays_in_fragment(monkeypatch):
    monkeypatch.setenv("ALTRON_HUD_PORT", "5001")
    monkeypatch.setenv("ALTRON_HUD_TOKEN", "tok")
    assert hud_popup.hud_url() == "http://127.0.0.1:5001/#tok".replace("#tok", "#token=tok")


def test_popup_dismiss_js_handles_escape_and_blur():
    assert "Escape" in hud_popup._DISMISS_JS and "'blur'" in hud_popup._DISMISS_JS


def test_blur_during_show_grace_is_ignored(monkeypatch):
    api = hud_popup._Api()
    hidden = []
    monkeypatch.setattr(hud_popup, "hide", lambda a: hidden.append(1))
    api.shown_at = hud_popup.time.monotonic()
    api.dismiss()
    assert not hidden
    api.shown_at -= 5
    api.dismiss()
    assert hidden


def test_main_hands_hud_token_to_island(monkeypatch):
    import main
    import ui_server
    seen = {}
    monkeypatch.setattr(main, "get_config_value", lambda *a, **k: "true")
    monkeypatch.setattr(main.subprocess, "Popen", lambda *a, **k: seen.update(k) or object())
    main.start_dynamic_island()
    assert seen["env"]["ALTRON_HUD_TOKEN"] == ui_server._HUD_TOKEN
    assert seen["env"]["ALTRON_HUD_PORT"] == str(ui_server._HUD_PORT)


def test_taskbar_hiding_sets_toolwindow_and_clears_appwindow():
    calls = {}

    class User32:
        def GetWindowLongPtrW(self, hwnd, idx):
            return hud_popup.WS_EX_APPWINDOW | 0x100  # app-window style plus an unrelated bit

        def SetWindowLongPtrW(self, hwnd, idx, value):
            calls["style"] = (idx, value)

        def SetWindowPos(self, *args):
            calls["pos"] = args
    hud_popup.hide_from_taskbar(42, User32())
    idx, value = calls["style"]
    assert idx == hud_popup.GWL_EXSTYLE
    assert value & hud_popup.WS_EX_TOOLWINDOW and not value & hud_popup.WS_EX_APPWINDOW and value & 0x100
    assert calls["pos"][-1] & 0x20  # SWP_FRAMECHANGED


def test_user_close_hides_but_parent_quit_really_closes(monkeypatch):
    api = hud_popup._Api()
    hidden = []
    monkeypatch.setattr(hud_popup, "hide", lambda a: hidden.append(1))
    assert hud_popup.on_closing(api) is False and hidden  # Alt+F4: cancelled, hidden instead
    api.quitting = True
    assert hud_popup.on_closing(api) is True


def test_exited_child_is_respawned_on_next_click(island):
    first, second = island.proc, FakeProc()
    island.panel.open_panel()
    first.exit_code = 1  # killed from Task Manager
    island.panel._spawn = lambda: second
    island.panel.is_open = False
    click(island)
    assert island.panel.is_open and island.panel._proc is second and second.sent[-1]["cmd"] == "show"


@pytest.mark.parametrize("err", [BrokenPipeError, OSError])
def test_broken_pipe_respawns_and_still_opens(island, err):
    island.panel.open_panel()
    fresh = FakeProc()
    island.panel._spawn = lambda: fresh

    def broken(s):
        raise err("pipe")
    island.proc.stdin.write = broken
    island.panel.is_open = False
    island.panel.open_panel()
    assert island.panel.is_open and island.panel._proc is fresh and fresh.sent[-1]["cmd"] == "show"


class FakeUser32:
    """Mouse/foreground state for OutsideClickWatcher; byref args expose the struct as ``._obj``."""

    def __init__(self, hwnd=100):
        self.down, self.cursor, self.rect, self.fg, self.roots, self.owners = False, (0, 0), (500, 100, 1700, 820), 0, {}, {}
        self.rects = {200: (800, 0, 1060, 54)}  # island HWND: physical rect, differs from the static fallback below

    def GetAsyncKeyState(self, vk):
        return 0x8000 if self.down and vk == 1 else 0

    def GetCursorPos(self, ref):
        ref._obj.x, ref._obj.y = self.cursor

    def GetWindowRect(self, hwnd, ref):
        r = ref._obj
        r.left, r.top, r.right, r.bottom = self.rects.get(hwnd, self.rect)
        return 1

    def GetForegroundWindow(self):
        return self.fg

    def GetAncestor(self, hwnd, flag):
        return self.roots.get(hwnd, hwnd)

    def GetWindow(self, hwnd, flag):
        return self.owners.get(hwnd, 0)


def _watcher(u, clock=lambda: 10.0):
    return hud_popup.OutsideClickWatcher(u, 100, (0, 0, 1, 1), island_hwnd=200, now=clock)


@pytest.mark.parametrize("cursor,dismiss", [
    ((50, 50), True),        # desktop / another app
    ((600, 300), False),     # inside the popup
    ((900, 20), False),      # on the island: its own click toggles, no double-toggle
])
def test_outside_click_dismisses_only_outside_popup_and_island(cursor, dismiss):
    u, t = FakeUser32(), [0.0]
    w = _watcher(u, lambda: t[0])
    t[0] = 1.0
    u.down, u.cursor = True, cursor
    assert w.should_dismiss() is dismiss


def test_tap_shorter_than_the_poll_is_still_a_click():
    """A touchpad tap goes down and up between two polls: only the "pressed since the last call" bit is left."""
    u, t = FakeUser32(), [0.0]
    w = _watcher(u, lambda: t[0])
    t[0], u.cursor = 1.0, (50, 50)
    u.GetAsyncKeyState = lambda vk: int(vk == 1)
    assert w.should_dismiss() is True


def test_button_already_held_at_show_is_not_a_click():
    u = FakeUser32()
    u.down, u.cursor = True, (50, 50)  # the click that opened the popup is still down
    assert _watcher(u).should_dismiss() is False


def test_fresh_press_needs_release_first_and_waits_out_grace():
    u, t = FakeUser32(), [0.0]
    u.down, u.cursor = True, (50, 50)
    w = _watcher(u, lambda: t[0])  # opened while the button is held
    t[0] = 1.0
    assert w.should_dismiss() is False  # still the same press
    u.down = False
    assert w.should_dismiss() is False
    u.down = True
    t[0] = 0.1
    assert w.should_dismiss() is False  # fresh press, but inside the 250 ms grace
    u.down = False
    w.should_dismiss()
    u.down, t[0] = True, 1.0
    assert w.should_dismiss() is True


def test_island_hit_test_uses_live_physical_window_rect():
    u, t = FakeUser32(), [1.0]
    w = _watcher(u, lambda: t[0])  # static island_rect (0, 0, 1, 1) is stale, GetWindowRect says 800..1060
    t[0] = 2.0
    u.down, u.cursor = True, (900, 20)
    assert w.should_dismiss() is False
    u.down = False
    w.should_dismiss()
    u.down, u.cursor = True, (1100, 20)
    assert w.should_dismiss() is True


def test_foreground_change_dismisses_only_after_popup_had_focus():
    u = FakeUser32()
    w = _watcher(u)
    u.fg = 7
    assert w.should_dismiss() is False  # Windows never gave us the foreground: do not auto-hide
    u.fg, u.roots = 100, {}
    assert w.should_dismiss() is False and w.had_focus
    u.fg = 7
    assert w.should_dismiss() is True   # focus gained, then lost to a foreign window (e.g. VS Code)
    for roots, owners in (({7: 100}, {}), ({7: 200}, {}), ({}, {7: 100})):  # popup child, island, owned dialog
        u.roots, u.owners = roots, owners
        assert w.should_dismiss() is False


def test_child_stderr_is_logged_on_exit(caplog):
    class P:
        stderr = iter(["Traceback", "boom"])

        def poll(self):
            return 1
    with caplog.at_level("WARNING"):
        ip.HudPopup._read_err(None, P())
    assert "exit 1" in caplog.text and "boom" in caplog.text


def test_hide_emits_hidden_json_event(capsys):
    class Win:
        hidden = False

        def hide(self):
            self.hidden = True
    api = hud_popup._Api()
    api.window, api.visible = Win(), True
    hud_popup.hide(api)
    assert json.loads(capsys.readouterr().out) == {"event": "hidden"} and not api.visible


def test_json_hidden_event_resets_open_state_so_next_click_opens(island):
    island.panel.open_panel()
    time.sleep(0.1)
    island.proc.lines.put('{"event": "hidden"}\n')
    for _ in range(40):
        time.sleep(0.025)
        QApplication.processEvents()
        if not island.panel.is_open:
            break
    assert not island.panel.is_open
    click(island)
    assert island.panel.is_open and island.proc.sent[-1]["cmd"] == "show"
    assert island.proc.sent[-1]["island_rect"] and island.proc.sent[-1]["island_hwnd"]
