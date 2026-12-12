"""One shared, cloak-aware window enumerator for list / close / find."""
import sys
from unittest.mock import MagicMock

import pytest

from src.agent import tools

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only")

WINS = {1: "Visual Studio Code", 2: "Settings", 3: "Windows Input Experience", 4: "Explorer"}
CLOAKED = {2}


@pytest.fixture
def fake_win(monkeypatch):
    import win32gui
    monkeypatch.setattr(win32gui, "EnumWindows", lambda cb, a: [cb(h, a) for h in WINS])
    monkeypatch.setattr(win32gui, "IsWindowVisible", lambda h: True)
    monkeypatch.setattr(win32gui, "GetWindowText", lambda h: WINS[h])
    monkeypatch.setattr(tools.desktop, "_is_cloaked", lambda h: h in CLOAKED)
    monkeypatch.setattr(tools.desktop, "_is_background_tool_window", lambda h: False)


def test_cloaked_and_overlay_windows_excluded_normal_kept(fake_win):
    assert tools.desktop._visible_windows() == [(1, "Visual Studio Code"), (4, "Explorer")]


def test_cloak_api_failure_fails_open(monkeypatch):
    import ctypes
    monkeypatch.setattr(ctypes, "windll", MagicMock(dwmapi=MagicMock(DwmGetWindowAttribute=MagicMock(side_effect=OSError))))
    assert tools.desktop._is_cloaked(1) is False


def test_cloaked_value_nonzero_detected(monkeypatch):
    import ctypes

    def fake(hwnd, attr, ref, size):
        assert attr == 14
        ref._obj.value = 2
        return 0
    monkeypatch.setattr(ctypes, "windll", MagicMock(dwmapi=MagicMock(DwmGetWindowAttribute=fake)))
    assert tools.desktop._is_cloaked(1) is True


def test_list_and_close_share_the_same_windows(fake_win, monkeypatch):
    listed = tools.desktop.handle_window_control({"action": "list"}).output["windows"]
    assert [w["hwnd"] for w in listed] == [1, 4]
    res = tools.desktop.handle_window_close({"title": "settings"})  # cloaked: invisible to close too
    assert not res.success and "No open window" in res.error
