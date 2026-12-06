"""Dynamic Island overlay: positioning, eye states, timers, hover/collapse, status wiring, toggle."""
import json
import math
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QRect
from PySide6.QtCore import QPropertyAnimation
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
    monkeypatch.setattr("src.ui.island_panel.spawn_popup", lambda: (_ for _ in ()).throw(OSError("no real popup in tests")))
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
    assert g.y() == screen.y() and g.size().toTuple() == di.CANVAS
    assert island.island_rect().size().toTuple() == di.COMPACT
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
        island.grab()  # repaint() is a no-op while hidden  # every expression paints without error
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
    assert island._revert.isActive() and 4000 <= island._revert.remainingTime() <= di.DONE_MS
    island._revert.timeout.emit()
    assert island.state == "idle"
    island.set_state("error")
    assert island._revert.isActive() and island._revert.remainingTime() > di.DONE_MS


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


def test_window_never_resizes_and_working_states_stay_compact(island):
    g = island.geometry()
    for state in di.STATES:
        island.set_state(state)
        assert island.geometry() == g
        assert island._expanded == (state in di.EXPAND_STATES)


def _enter(island, x=260.0):
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QEnterEvent, QMouseEvent
    pos = QPointF(x, 30)
    island.enterEvent(QEnterEvent(pos, pos, pos))
    island.mouseMoveEvent(QMouseEvent(QEvent.MouseMove, pos, pos, Qt.NoButton, Qt.NoButton, Qt.NoModifier))


def test_hover_expands_and_eyes_follow_cursor(island):
    from PySide6.QtCore import QEvent
    _enter(island)
    assert island._hovered and island._expanded and island._spring.isActive()
    assert island._look_target.x() > 0 and island._frame.isActive()
    for _ in range(40):
        island._tick()
    assert 1 < island._look.x() <= di.LOOK
    island.leaveEvent(QEvent(QEvent.Leave))
    for _ in range(40):
        island._tick()
    assert abs(island._look.x()) < 0.1 and not island._frame.isActive()


def test_click_does_not_change_expansion(island):
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    pos = QPointF(75, 20)
    for button in (Qt.LeftButton, Qt.RightButton):
        island.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, pos, pos, button, button, Qt.NoModifier))
    assert not island._expanded and island.island_rect().size().toTuple() == di.COMPACT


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
    island.set_state("alert")
    assert island._spring.isActive()
    for _ in range(120):
        clock[0] += 0.016
        island._spring_tick()
    assert not island._spring.isActive() and island._p == 1.0
    assert island.mask().boundingRect().size() == island.island_rect().toAlignedRect().size()


def test_collapse_uses_bezier_without_overshoot_and_ends_compact(island, monkeypatch):
    island.set_state("alert")
    island._p = 1.0
    island._spring.stop()
    island._expanded_at = 0.0  # long past the minimum show time
    island.set_state("idle")
    assert not island._expanded and not island._spring.isActive()
    anim = island._collapse
    assert anim.easingCurve().type() == di.QEasingCurve.BezierSpline and anim.duration() == di.COLLAPSE_MS
    vals = []
    for t in range(0, di.COLLAPSE_MS + 1, 20):
        anim.setCurrentTime(t)
        vals.append(island._p)
    assert all(0.0 <= v <= 1.0 for v in vals) and vals == sorted(vals, reverse=True)
    assert island._p == 0.0
    island._collapse.finished.emit()
    assert island.mask().boundingRect().size().toTuple() == di.COMPACT


def test_collapse_inside_min_show_is_deferred(island, monkeypatch):
    clock = [50.0]
    monkeypatch.setattr(di.time, "monotonic", lambda: clock[0])
    island.set_state("alert")
    clock[0] += 0.1
    island.set_state("idle")
    assert island._expanded and island._min_show.isActive()
    clock[0] += 1.0
    island._min_show.timeout.emit()
    assert not island._expanded


def test_rapid_state_flips_do_not_collapse_or_flicker(island):
    island.set_state("done")
    island.set_state("thinking")  # not wanted, but the minimum show time defers the collapse
    assert island._expanded
    island.set_state("alert")
    assert island._expanded and not island._min_show.isActive()


def test_expanding_again_cancels_collapse(island):
    island.set_state("alert")
    island._expanded_at = 0.0
    island.set_state("idle")
    assert island._collapse.state() == QPropertyAnimation.Running
    island.set_state("error")
    assert island._collapse.state() != QPropertyAnimation.Running and island._spring.isActive()


@pytest.mark.parametrize("state,has_wash", [("idle", False), ("listening", True), ("thinking", True),
                                            ("executing", True), ("alert", True), ("done", True),
                                            ("error", True)])
def test_alert_wash_per_state_and_paints_at_all_progress(island, state, has_wash):
    island.set_state(state)
    for _ in range(80):
        island._tick()
    assert (island._wash_a > 0) == has_wash
    if has_wash:
        assert island._wash_color.name() == di.WASH[state].name()
    for p in (0.0, 0.5, 1.0):
        island._p = p
        island.grab()  # repaint() is a no-op while hidden


def test_island_rect_stays_centered_flush_top_within_canvas(island):
    for p in (0.0, 0.3, 1.0, 1.15):
        island._p = p
        r = island.island_rect()
        assert r.top() == 0 and r.width() <= di.CANVAS[0] and r.height() <= di.CANVAS[1]
        assert r.center().x() == pytest.approx(di.CANVAS[0] / 2)


def test_close_stops_all_timers(island):
    island.set_state("thinking")
    island.close()
    island.set_state("alert")
    island.close()
    assert not any(t.isActive() for t in (island._frame, island._blink, island._revert, island._spring,
                                          island._min_show))
    assert island._collapse.state() != QPropertyAnimation.Running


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
    assert island.geometry().size().toTuple() == di.CANVAS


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


def _spy(island, monkeypatch):
    eyes, texts = [], []
    orig = island._paint_eyes
    monkeypatch.setattr(island, "_paint_eyes", lambda p, c, sc=1.0: (eyes.append((c, sc)), orig(p, c, sc)))
    monkeypatch.setattr(di.QPainter, "drawText", lambda self, rect, flags, text: texts.append((rect, text)))
    return eyes, texts


def _settle(island):
    island._p = 1.0
    island._spring.stop()


def test_eyes_are_centered_and_scale_with_island_when_idle_or_hover(island, monkeypatch):
    eyes, texts = _spy(island, monkeypatch)
    cx = di.CANVAS[0] / 2
    for p in (0.0, 0.4, 1.0):
        island._p = p
        island.grab()
        c, sc = eyes[-1]
        h = island.island_rect().height()
        assert c.x() == pytest.approx(cx, abs=0.5) and c.y() == pytest.approx(h / 2, abs=1)
        assert sc == pytest.approx(h / di.COMPACT[1], abs=0.05)
    assert eyes[-1][1] > eyes[0][1]  # proportionally larger when expanded
    _enter(island)
    _settle(island)
    island.grab()
    assert island.island_rect().size().toTuple() == di.HOVER and texts == []


@pytest.mark.parametrize("state", di.STATES)
def test_no_text_and_centered_eyes_in_every_state(island, monkeypatch, state):
    eyes, texts = _spy(island, monkeypatch)
    island.set_state(state)
    _settle(island)
    island.grab()
    r = island.island_rect()
    c, _ = eyes[-1]
    assert texts == []
    assert c.x() == pytest.approx(r.center().x(), abs=0.5) and c.y() == pytest.approx(r.height() / 2, abs=1)
    if state in di.EXPAND_STATES:
        assert r.size().toTuple() == di.HOVER  # one expanded size: no width jump between expanded states


def test_expanded_state_change_keeps_size_and_has_no_text_api(island):
    _enter(island)
    _settle(island)
    for state in ("done", "alert", "error", "idle"):
        island.set_state(state)
        assert island.island_rect().size().toTuple() == di.HOVER
    assert not hasattr(di, "LABEL") and not hasattr(island, "_text_alpha")
