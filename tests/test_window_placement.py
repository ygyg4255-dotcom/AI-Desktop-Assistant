"""Window move / resize / restore / snap: what is reported is what Windows did, read back after the call."""
import sys
import types

import pytest

from src.agent import tools
from src.agent.executor import clean_tool_confirmation
from src.agent.local_router import match_local_intent
from src.agent.working_state import WorkingState

GEMINI, WORK = 7, (0, 0, 1920, 1020)


class Desk:
    """One fake window. ``limit`` rewrites the rectangle an app accepts; ``frozen`` ignores every request."""

    def __init__(self):
        self.rect, self.show, self.normal = (300, 200, 1000, 700), 1, (300, 200, 1000, 700)
        self.limit, self.frozen, self.denied = (lambda r: r), False, False

    def move(self, h, x, y, w, ht, repaint):
        if self.denied:
            raise OSError("Access is denied.")
        if not self.frozen:
            self.rect = self.normal = self.limit((x, y, x + w, y + ht))

    def show_window(self, h, cmd):
        if self.frozen or self.denied:
            return
        self.show = {9: 1, 3: 3, 6: 2}[cmd]
        self.rect = {1: self.normal, 3: (-8, -8, 1928, 1028), 2: (-32000, -32000, -31840, -31972)}[self.show]


@pytest.fixture
def desk(monkeypatch):
    d = Desk()
    monkeypatch.setitem(sys.modules, "win32gui", types.SimpleNamespace(
        GetWindowRect=lambda h: d.rect, GetWindowPlacement=lambda h: (0, d.show, (0, 0), (0, 0), d.normal),
        MoveWindow=d.move, ShowWindow=d.show_window, SetForegroundWindow=lambda h: None))
    monkeypatch.setitem(sys.modules, "win32con", types.SimpleNamespace(
        SW_RESTORE=9, SW_MAXIMIZE=3, SW_MINIMIZE=6, MONITOR_DEFAULTTONEAREST=2, MONITOR_DEFAULTTONULL=0))
    monkeypatch.setitem(sys.modules, "win32api", types.SimpleNamespace(
        MonitorFromWindow=lambda h, f: 1, GetMonitorInfo=lambda m: {"Work": WORK},
        MonitorFromRect=lambda r, f: 1 if r[0] < 1920 and r[2] > 0 and r[1] < 1080 and r[3] > 0 else 0))
    user32 = types.SimpleNamespace(
        IsWindow=lambda h: h == GEMINI, ShowWindow=d.show_window, IsIconic=lambda h: d.show == 2, IsZoomed=lambda h: d.show == 3,
        SetForegroundWindow=lambda h: None, GetForegroundWindow=lambda: GEMINI)
    monkeypatch.setattr("ctypes.windll", types.SimpleNamespace(user32=user32), raising=False)
    monkeypatch.setattr("platform.system", lambda: "Windows")
    monkeypatch.setattr(tools.desktop, "_visible_windows", lambda: [(GEMINI, "Google Gemini")])
    monkeypatch.setattr(tools.desktop, "_window_pid", lambda h: 1)
    monkeypatch.setattr(tools.desktop, "find_matching_window", lambda q: (GEMINI, "Google Gemini"))
    monkeypatch.setattr(tools.desktop, "_with_foreground", lambda r: r)
    monkeypatch.setattr(tools.desktop.geo, "ensure_dpi_aware", lambda: True)
    monkeypatch.setattr(tools.desktop.time, "sleep", lambda s: None)
    monkeypatch.setattr(tools.desktop, "_placed", {})
    return d


def control(action, **kw):
    return tools.handle_window_control({"action": action, "title": "gemini", **kw})


def snap(position):
    return tools.handle_move_application_window({"window_query": "gemini", "position": position})


def test_get_rect_reads_and_changes_nothing(desk):
    out = control("get_rect").output
    assert out["rect"] == {"x": 300, "y": 200, "width": 700, "height": 500, "state": "normal"}
    assert out["work_area"] == {"x": 0, "y": 0, "width": 1920, "height": 1020} and desk.rect == (300, 200, 1000, 700)


def test_move_and_resize_keep_what_was_not_given(desk):
    out = control("move", x=1000).output
    assert desk.rect == (1000, 200, 1700, 700) and out["verified"] and out["changed"]
    assert control("resize", width=500, height=400).success and desk.rect == (1000, 200, 1500, 600)
    assert control("move", x=10, y=20, width=600, height=300).success and desk.rect == (10, 20, 610, 320)


# --- honest reporting --------------------------------------------------------------------------------------

@pytest.mark.parametrize("call", [
    lambda: control("move", x=900, y=100), lambda: control("resize", width=400, height=300),
    lambda: snap("right"), lambda: snap("maximize"), lambda: snap("minimize")])
def test_a_window_that_did_not_move_is_a_failure(desk, call):
    desk.frozen = True
    res = call()
    assert not res.success and "Not done" in res.error and "x=300, y=200, 700x500" in res.error
    text = clean_tool_confirmation("", "move_application_window", {}, res, "move it")
    assert "✅" not in text and "Not done" in text


def test_a_size_the_app_limits_is_not_reported_as_done(desk):
    desk.limit = lambda r: (r[0], r[1], max(r[2], r[0] + 600), max(r[3], r[1] + 400))
    res = control("resize", width=200, height=100)
    assert not res.success and "200x100" in res.error and "now at x=300, y=200, 600x400" in res.error


def test_a_refusal_by_windows_is_reported_with_its_reason(desk):
    desk.denied = True
    res = control("move", x=0, y=0)
    assert not res.success and "Access is denied" in res.error and "Not done" in res.error


@pytest.mark.parametrize("message,word", [("move it right", "already"), ("حركها لليمين", "أصلا")])
def test_a_window_already_in_place_is_not_reported_as_moved(desk, message, word):
    assert snap("right").output["changed"]
    res = snap("right")
    assert res.success and res.output["changed"] is False
    text = clean_tool_confirmation("", "move_application_window", {}, res, message)
    assert word in text and "✅" not in text


def test_an_unchanged_move_says_so(desk):
    out = control("move", x=300, y=200).output
    assert out["changed"] is False and "nothing changed" in out["message"]


def test_a_failed_window_action_leaves_a_receipt_for_the_reply(desk):
    desk.frozen, ws = True, WorkingState()
    ws.begin_turn()
    call = {"action": "resize", "hwnd": GEMINI, "width": 400, "height": 300}
    ws.record("window_control", call, tools.handle_window_control(call))
    assert [(i["name"], i["status"]) for i in ws.turn_items()] == [("Google Gemini", "failed")]
    desk.frozen = False
    ws.record("window_control", call, tools.handle_window_control(call))
    assert ws.turn_items() == []  # the retry worked


def test_a_wrong_title_is_not_an_item_that_stays_open(desk):
    ws = WorkingState()
    ws.begin_turn()
    call = {"action": "move", "title": "gemni", "x": 0}
    ws.record("window_control", call)
    ws.record("window_control", call, tools.handle_window_control(call))
    assert ws.turn_items() == []


def test_resizing_a_maximized_window_starts_from_the_visible_area(desk):
    desk.show_window(GEMINI, 3)
    assert control("resize", width=1500, height=900).success and desk.rect == (0, 0, 1500, 900)


# --- put it back / never move unasked ------------------------------------------------------------------------

def test_restore_puts_back_the_place_before_ultrons_first_change(desk):
    control("resize", width=500, height=400)
    snap("right")
    assert control("restore").success and desk.rect == (300, 200, 1000, 700)


def test_restore_returns_a_maximized_window_to_maximized(desk):
    desk.show_window(GEMINI, 3)
    snap("left")
    assert desk.show == 1
    assert control("restore").success and desk.show == 3


def test_restore_without_a_known_place_does_not_guess(desk):
    res = control("restore")
    assert not res.success and "no earlier position" in res.error and desk.rect == (300, 200, 1000, 700)


def test_restore_forgets_a_place_once_the_user_moved_the_window(desk):
    control("move", x=0, y=0)
    desk.rect = desk.normal = (50, 60, 750, 560)
    assert not control("restore").success and desk.rect == (50, 60, 750, 560)


@pytest.mark.parametrize("show,expected", [(3, 3), (1, 1), (2, 1)])
def test_focus_never_changes_a_visible_windows_size(desk, show, expected):
    desk.show_window(GEMINI, {3: 3, 1: 9, 2: 6}[show])
    before = desk.rect
    assert control("focus").success and desk.show == expected
    assert show == 2 or desk.rect == before


# --- input checks --------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kw,word", [
    ({}, "x or y"), ({"x": "left"}, "numbers"), ({"x": float("inf")}, "numbers"), ({"x": 5000, "y": 0}, "off the screen"),
    ({"x": 0, "y": -900}, "off the screen"), ({"x": 0, "width": 0}, "larger than 0")])
def test_bad_or_unreachable_targets_are_refused_before_moving(desk, kw, word):
    res = control("move", **kw)
    assert not res.success and word in res.error and desk.rect == (300, 200, 1000, 700)


def test_only_listed_windows_can_be_placed(desk, monkeypatch):
    monkeypatch.setattr(tools.desktop, "_visible_windows", lambda: [])  # Ultron's island and hidden windows are not listed
    res = tools.handle_window_control({"action": "move", "hwnd": GEMINI, "x": 0, "y": 0})
    assert not res.success and "not found" in res.error and desk.rect == (300, 200, 1000, 700)


def test_log_has_the_rectangles_but_not_the_title(desk, caplog):
    with caplog.at_level("INFO"):
        control("move", x=0, y=0)
    assert "x=300, y=200, 700x500 -> x=0, y=0, 700x500" in caplog.text and "Gemini" not in caplog.text


def test_follow_up_knows_which_window_was_touched(desk):
    ws = WorkingState()
    ws.update("window_control", {"action": "resize", "title": "gemini"}, control("resize", width=500).output)
    assert ws.last_focused_window == {"title": "Google Gemini", "hwnd": GEMINI}
    ws.update("move_application_window", {}, snap("left").output)
    assert ws.last_focused_window["hwnd"] == GEMINI


@pytest.mark.parametrize("text", ["صغر النافذة قليلا", "كبر نافذة كروم شوية", "move the chrome window a bit to the right", "minimize chrome window slightly"])
def test_a_bit_is_never_run_as_a_preset(text):
    assert match_local_intent(text) is None


def test_a_plain_minimize_still_runs_locally():
    assert match_local_intent("صغر نافذة كروم")["tool_input"] == {"window_query": "نافذة كروم", "position": "minimize"}


@pytest.mark.parametrize("message,word", [("move the chrome window to the right", "already"), ("حرك نافذة كروم لليمين", "أصلا")])
@pytest.mark.parametrize("local", [True, False])
def test_the_reply_itself_says_nothing_changed(desk, tmp_path, monkeypatch, message, word, local):
    from src.agent import executor as executor_mod
    from tests.test_history_memory import make_agent
    monkeypatch.setenv("ALTRON_DATA_DIR", str(tmp_path))
    ex, ai = make_agent(tmp_path, monkeypatch)
    if not local:
        monkeypatch.setattr(executor_mod, "match_local_intent", lambda m: None)
        ai.make_tool_request.return_value = {"content": [{"type": "tool_use", "id": "t", "name": "move_application_window",
                                                          "input": {"window_query": "chrome", "position": "right"}}]}
    moved, again = ex._process_sync(message).content, ex._process_sync(message).content
    assert "✅" in moved and word not in moved
    assert word in again and "✅" not in again and ai.make_tool_request.called is not local
    assert any("؀" <= c <= "ۿ" for c in again.replace("Google Gemini", "")) is (word != "already")
