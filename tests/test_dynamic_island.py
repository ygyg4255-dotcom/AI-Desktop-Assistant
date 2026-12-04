"""Dynamic Island overlay: positioning, eye states, timers, hover/collapse, status wiring, toggle."""
import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QRect
from PySide6.QtWidgets import QApplication

import main
from src.ui import dynamic_island as di


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    if not isinstance(app, QApplication):
        pytest.skip("a non-widget Qt application already exists")
    return app


@pytest.fixture
def island(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("ALTRON_DATA_DIR", str(tmp_path))
    w = di.DynamicIsland()
    yield w
    w.close()
    w.deleteLater()


@pytest.mark.parametrize("screen,size,expected", [
    (QRect(0, 0, 1920, 1080), di.COMPACT, QRect(885, 0, 150, 36)),
    (QRect(0, 0, 1536, 864), di.COMPACT, QRect(693, 0, 150, 36)),  # 2560x1440 @ 166% scale (logical px)
    (QRect(-1920, 0, 1920, 1080), di.COMPACT, QRect(-1035, 0, 150, 36)),  # primary left of origin
])
def test_notch_is_centered_and_flush_top(screen, size, expected):
    rect = di.notch_rect(screen, size)
    assert rect == expected
    assert rect.y() == screen.y()


def test_initial_geometry_flush_top_center(island):
    screen = island._screen.geometry()
    g = island.geometry()
    assert g.y() == screen.y() and g.size().toTuple() == di.COMPACT
    assert abs((g.x() + g.width() / 2) - (screen.x() + screen.width() / 2)) <= 1


@pytest.mark.parametrize("phase,prev,state", [
    ("listening", "idle", "listening"), ("thinking", "listening", "thinking"),
    ("executing_tool", "thinking", "executing"), ("awaiting_approval", "executing", "alert"),
    ("error", "thinking", "error"), ("idle", "thinking", "done"), ("idle", "executing", "done"),
    ("idle", "listening", "idle"), ("unknown", "thinking", "thinking"),
    ("idle", "error", "error"), ("idle", "done", "done"),  # hold the color; the revert timer fades it
])
def test_state_for_phase(phase, prev, state):
    assert di.state_for_phase(phase, prev) == state


def test_all_states_and_frame_timer_lifecycle(island):
    for state in di.STATES:
        island.set_state(state)
        assert island.state == state
        for _ in range(200):
            island._tick()  # let the color fade settle
        assert island._frame.isActive() == (state in di.ANIMATED)
        island.repaint()  # every expression paints without error
    island.set_state("bogus")
    assert island.state == "idle"


def test_idle_blinks_and_stops_frame_after_blink(island, monkeypatch):
    island.set_state("idle")
    assert island._blink.isActive() and not island._frame.isActive()
    island._start_blink()
    assert island._frame.isActive()
    island._blink_until = 0
    island._tick()
    assert not island._frame.isActive() and island._blink.isActive()
    island.set_state("thinking")
    assert not island._blink.isActive()


def test_done_and_error_revert_to_idle(island):
    island.set_state("done")
    assert island._revert.isActive() and 2000 <= island._revert.remainingTime() <= di.DONE_MS
    island._revert.timeout.emit()
    assert island.state == "idle"
    island.set_state("error", hold_ms=di.HOLD_MS)
    assert island._revert.isActive()


@pytest.mark.parametrize("state,color", [
    ("idle", "#ffffff"), ("listening", "#3b82f6"), ("thinking", "#3b82f6"), ("executing", "#3b82f6"),
    ("done", "#22c55e"), ("error", "#ef4444"),
])
def test_eye_color_per_state_and_smooth_return_to_white(island, state, color):
    island.set_state(state)
    assert island.eye_color().name() == color
    for _ in range(80):
        island._tick()
    assert island._shown.name() == color
    island.set_state("idle")
    island._tick()
    if state != "idle":
        assert island._shown.name() not in (color, "#ffffff") or state == "listening"  # mid-fade
    for _ in range(80):
        island._tick()
    assert island._shown.name() == "#ffffff"


def test_executing_never_resizes(island):
    for state in di.STATES:
        island.set_state(state)
        assert island.size().toTuple() == di.COMPACT
    assert not hasattr(island, "set_expanded")


def test_hover_does_not_expand_but_eyes_follow_cursor(island):
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QEnterEvent, QMouseEvent
    from PySide6.QtCore import Qt
    pos = QPointF(140, 30)
    island.enterEvent(QEnterEvent(pos, pos, pos))
    assert island._hovered
    island.mouseMoveEvent(QMouseEvent(QEvent.MouseMove, pos, pos, Qt.NoButton, Qt.NoButton, Qt.NoModifier))
    assert island._look_target.x() > 0 and island._frame.isActive()
    for _ in range(40):
        island._tick()
    assert island._look.x() > 1 and island._look.x() <= di.LOOK
    island.leaveEvent(QEvent(QEvent.Leave))
    for _ in range(40):
        island._tick()
    assert abs(island._look.x()) < 0.1 and not island._frame.isActive()


def test_click_and_hover_keep_capsule_compact_while_eyes_track(island):
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QEnterEvent, QMouseEvent
    pos = QPointF(140, 30)
    island.enterEvent(QEnterEvent(pos, pos, pos))
    island.mouseMoveEvent(QMouseEvent(QEvent.MouseMove, pos, pos, Qt.NoButton, Qt.NoButton, Qt.NoModifier))
    for button in (Qt.LeftButton, Qt.RightButton):
        island.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, pos, pos, button, button, Qt.NoModifier))
    assert island.size().toTuple() == di.COMPACT
    for _ in range(40):
        island._tick()
    assert island._look.x() > 1


def test_no_text_is_rendered(island, monkeypatch):
    calls = []
    monkeypatch.setattr(di.QPainter, "drawText", lambda *a, **k: calls.append(a))
    assert not hasattr(island, "text")
    island.repaint()
    assert calls == []


def test_close_stops_all_timers(island):
    island.set_state("thinking")
    island.close()
    assert not any(t.isActive() for t in (island._frame, island._blink, island._revert))


def _write(path, **status):
    path.write_text(json.dumps(status), encoding="utf-8")


def test_follower_drives_states_toasts_and_telegram(island, tmp_path):
    status = tmp_path / "status.json"
    f = di.StatusFollower(island, path=status)
    _write(status, phase="idle", logs=[], toast={"id": 3, "text": "old toast"})
    f.poll()
    assert island.state == "idle"  # a toast present at startup is not replayed
    f.apply({"phase": "thinking", "logs": ["User: hi"]})
    assert island.state == "thinking"
    f.apply({"phase": "executing_tool", "logs": ["User: open notepad"]})
    assert island.state == "executing"
    f.apply({"phase": "idle", "logs": ["Altron: done"]})
    assert island.state == "done"
    f.apply({"phase": "idle", "logs": ["Altron: done"], "toast": {"id": 4, "text": "Battery at 15%"}})
    assert island.state == "alert" and island._revert.isActive()
    f.apply({"phase": "idle", "logs": ["Telegram: status?"], "toast": {"id": 4, "text": "Battery at 15%"}})
    assert island.size().toTuple() == di.COMPACT


def test_first_toast_after_toastless_start_is_shown(island, tmp_path):
    f = di.StatusFollower(island, path=tmp_path / "status.json")
    f.apply({"phase": "idle", "logs": []})  # fresh status.json has no toast key
    f.apply({"phase": "idle", "logs": [], "toast": {"id": 1, "text": "Battery at 90%"}})
    assert island.state == "alert"


def test_follower_skips_unchanged_and_bad_files(island, tmp_path):
    status = tmp_path / "status.json"
    f = di.StatusFollower(island, path=status)
    f.poll()  # missing file: no crash
    status.write_text("{not json", encoding="utf-8")
    f.poll()
    assert f._mtime is None
    _write(status, phase="listening")
    f.poll()
    assert island.state == "listening"
    island.set_state("idle")
    f.poll()  # unchanged mtime: not re-applied
    assert island.state == "idle"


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
