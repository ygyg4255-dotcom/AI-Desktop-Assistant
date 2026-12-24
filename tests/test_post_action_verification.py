"""Stage 3A: file/app/window post-action verification and browser tab/session robustness."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import psutil
import pytest

from src.agent import tools as T, verifiers
from src.services import browser_service as bs
from tests.test_browser_cdp import env  # noqa: F401  (fixture)


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setattr(T.files, "resolve_user_path", lambda p: tmp_path / p)
    monkeypatch.setattr(T.apps, "_CLOSE_GRACE", 0)
    return tmp_path


# ---- files ----
def test_write_verified(tmp_path):
    r = T.handle_file_write({"path": "a.txt", "content": "hi"}, approved=True)
    assert r.success and (tmp_path / "a.txt").read_text() == "hi"


def test_write_unverified_fails(monkeypatch):
    monkeypatch.setattr(T.files, "_verify_file", lambda p, n: "gone")
    r = T.handle_file_write({"path": "a.txt", "content": "hi"}, approved=True)
    assert not r.success and "not verified" in r.error


@pytest.mark.parametrize("text", ["one\ntwo\n", "one\r\ntwo\r\n", "السطر الأول\nالسطر الثاني\n"],
                         ids=["lf", "crlf", "arabic"])
def test_multiline_write_saves_the_exact_bytes(tmp_path, text):
    r = T.handle_file_write({"path": "a.txt", "content": text}, approved=True)
    assert r.success, r.error
    assert (tmp_path / "a.txt").read_bytes() == text.encode("utf-8")
    assert r.output["bytes_written"] == len(text.encode("utf-8"))


@pytest.mark.parametrize("bad", ["x\ud83d", None], ids=["lone_surrogate", "not_text"])
def test_unencodable_write_keeps_the_existing_file(tmp_path, bad):
    (tmp_path / "a.txt").write_bytes(b"keep me")
    r = T.handle_file_write({"path": "a.txt", "content": bad}, approved=True)
    assert not r.success
    assert (tmp_path / "a.txt").read_bytes() == b"keep me"
    assert "Nothing was written" in r.error


@pytest.mark.parametrize("before, after", [
    ("a\nb\nc\n", "a\nX\nY\nc\n"),
    ("a\r\nb\r\nc\r\n", "a\r\nX\r\nY\r\nc\r\n"),
    ("a\nb\nc\r\nd\n", "a\nX\nY\nc\r\nd\n"),  # untouched lines keep their own ending
], ids=["lf", "crlf", "mixed"])
def test_code_edit_keeps_line_endings(tmp_path, before, after):
    (tmp_path / "a.py").write_bytes(before.encode())
    r = T.handle_code_edit({"path": "a.py", "old_string": "a\nb", "new_string": "a\nX\nY"}, approved=True)
    assert r.success, r.error
    assert (tmp_path / "a.py").read_bytes() == after.encode()


def test_unencodable_code_edit_keeps_the_existing_file(tmp_path):
    (tmp_path / "a.py").write_bytes(b"a = 1\n")
    r = T.handle_code_edit({"path": "a.py", "old_string": "1", "new_string": "\ud83d"}, approved=True)
    assert not r.success and (tmp_path / "a.py").read_bytes() == b"a = 1\n"


def test_verify_file_detects_missing_and_size(tmp_path):
    assert "does not exist" in T._verify_file(tmp_path / "x", 0)
    (tmp_path / "e").write_text("")
    assert "expected 5" in T._verify_file(tmp_path / "e", 5)
    assert T._verify_file(tmp_path / "e", 0) is None


def test_copy_and_move_verified(tmp_path):
    (tmp_path / "s.txt").write_text("data")
    assert T.handle_file_copy({"source": "s.txt", "destination": "c.txt"}, approved=True).success
    assert (tmp_path / "c.txt").read_text() == "data"
    assert T.handle_file_move({"source": "s.txt", "destination": "m.txt"}, approved=True).success
    assert not (tmp_path / "s.txt").exists() and (tmp_path / "m.txt").exists()


def test_move_into_existing_folder_verified(tmp_path):
    (tmp_path / "s.txt").write_text("d")
    (tmp_path / "dir").mkdir()
    assert T.handle_file_move({"source": "s.txt", "destination": "dir"}, approved=True).success


def _move_and_verify(monkeypatch, tmp_path, source, destination):
    monkeypatch.setattr(verifiers, "resolve_user_path", lambda p: tmp_path / p)
    args = {"source": source, "destination": destination}
    r = T.handle_file_move(args, approved=True)
    return r, verifiers.verify_result("file_move", args, r) if r.success else r.error


@pytest.mark.parametrize("source,destination,lands", [
    ("Old", "New", "New"), ("Old", "old", "old"), ("Old", "Box", "Box/Old"), ("Old", "made/New", "made/New"),
    ("s.txt", "S.txt", "S.txt"), ("s.txt", "Box", "Box/s.txt"),
])
@pytest.mark.parametrize("other_drive", [False, True])
def test_rename_or_move_is_verified_where_it_lands(tmp_path, monkeypatch, source, destination, lands, other_drive):
    (tmp_path / "Old").mkdir()
    (tmp_path / "Old" / "f.txt").write_text("d")
    (tmp_path / "Box").mkdir()
    (tmp_path / "s.txt").write_text("d")
    if other_drive:
        if source.lower() == destination.lower():
            pytest.skip("a case-only rename stays on its drive")

        def exdev(a, b, **k):
            raise OSError(18, "other drive")
        monkeypatch.setattr(T.files.shutil.os, "rename", exdev)
    r, problem = _move_and_verify(monkeypatch, tmp_path, source, destination)
    assert r.success and problem is None
    target = tmp_path / lands
    assert target.name in [p.name for p in target.parent.iterdir()]  # the exact case is on disk


def test_folder_move_that_did_nothing_still_fails(tmp_path, monkeypatch):
    (tmp_path / "Old").mkdir()
    (tmp_path / "Box").mkdir()
    monkeypatch.setattr(T.files.shutil, "move", lambda a, b: None)
    for destination in ("New", "Box"):
        r, problem = _move_and_verify(monkeypatch, tmp_path, "Old", destination)
        assert not r.success and "not verified" in problem
        args = {"source": "Old", "destination": destination}  # the second check on its own must not pass it either
        assert verifiers.verify_result("file_move", args, T.ToolResult(True, {"final_path": str(tmp_path / destination)}))


def test_copy_missing_destination_fails(tmp_path, monkeypatch):
    (tmp_path / "s.txt").write_text("data")
    monkeypatch.setattr(T.files.shutil, "copy2", lambda a, b: None)  # silently does nothing
    r = T.handle_file_copy({"source": "s.txt", "destination": "c.txt"}, approved=True)
    assert not r.success and "not verified" in r.error


def test_move_silent_noop_fails(tmp_path, monkeypatch):
    (tmp_path / "s.txt").write_text("d")
    monkeypatch.setattr(T.files.shutil, "move", lambda a, b: None)
    r = T.handle_file_move({"source": "s.txt", "destination": "m.txt"}, approved=True)
    assert not r.success and "not verified" in r.error


def test_delete_verified_and_unverified(tmp_path, monkeypatch):
    f = tmp_path / "d.txt"
    f.write_text("x")
    monkeypatch.setattr(T.files, "_recycle", lambda p: p.unlink())
    assert T.handle_file_delete({"path": "d.txt"}, approved=True).success
    f.write_text("x")
    monkeypatch.setattr(T.files, "_recycle", lambda p: None)  # claims success, file remains
    r = T.handle_file_delete({"path": "d.txt"}, approved=True)
    assert not r.success and "still exists" in r.error


# ---- app / window ----
def test_app_close_survivor_is_failure(monkeypatch):
    p = SimpleNamespace(pid=1, info={"pid": 1, "name": "brave.exe"}, terminate=lambda: None, is_running=lambda: True)
    monkeypatch.setattr(psutil, "process_iter", lambda attrs=None: [p])
    monkeypatch.setattr(T.apps, "_post_wm_close", lambda pids: None)
    r = T.handle_app_close({"app_name": "brave"})
    assert not r.success and "still running" in r.error


def _user32(monkeypatch, **fns):
    u = MagicMock(**fns)
    u.IsWindow.return_value = True
    monkeypatch.setattr("ctypes.windll", SimpleNamespace(user32=u), raising=False)
    monkeypatch.setattr("platform.system", lambda: "Windows")
    return u


def test_window_minimize_verified_and_unverified(monkeypatch):
    u = _user32(monkeypatch)
    u.IsIconic.return_value = True
    assert T.handle_window_control({"action": "minimize", "hwnd": 5}).success
    u.IsIconic.return_value = False
    r = T.handle_window_control({"action": "minimize", "hwnd": 5})
    assert not r.success and "not verified" in r.error


def test_window_focus_refused_and_missing(monkeypatch):
    u = _user32(monkeypatch)
    u.GetForegroundWindow.return_value = 9
    assert not T.handle_window_control({"action": "focus", "hwnd": 5}).success
    u.GetForegroundWindow.return_value = 5
    assert T.handle_window_control({"action": "focus", "hwnd": 5}).success
    u.IsWindow.return_value = False
    assert "not found" in T.handle_window_control({"action": "maximize", "hwnd": 5}).error


# ---- browser ----
@pytest.mark.parametrize("q", ["-1", "3", "99"])
def test_invalid_tab_index_rejected(env, q):
    svc, pages, *_ = env
    r = svc.switch_tab(q)
    assert r["ok"] is False and "valid indexes 0-2" in r["error"]
    assert svc.close_tab(q)["ok"] is False and len(pages) == 3


def test_switch_verified_and_closed_tab(env):
    svc, pages, *_ = env
    r = svc.switch_tab("1")
    assert r["ok"] and r["tab"]["index"] == 1 and r["visible"] is False  # fixture page reports "hidden"
    pages[1].bring_to_front.side_effect = lambda: pages.remove(pages[1])
    assert svc.switch_tab("github.com/a")["ok"] is False


def test_close_verified_open_count(env):
    svc, pages, *_ = env
    r = svc.close_tab("0")
    assert r["ok"] and r["open_tabs"] == 2 and len(pages) == 2


def test_disconnected_browser_gives_actionable_error(env):
    svc, _p, _b, pw = env
    pw.chromium.connect_over_cdp.side_effect = Exception("ECONNREFUSED")
    with patch.object(bs.BrowserService, "_auto_launch", return_value=False):
        with patch("src.services.browser_service.get_browser_service", return_value=svc):
            r = T.handle_browser_list_tabs({})
    assert not r.success and "remote-debugging-port" in r.error and "Traceback" not in r.error


def test_mid_action_failure_is_clean_error(env):
    svc, pages, *_ = env
    pages[0].title.side_effect = RuntimeError("Target page, context or browser has been closed\n  at long.trace")
    with patch("src.services.browser_service.get_browser_service", return_value=svc):
        r = T.handle_browser_list_tabs({})
    assert not r.success and "long.trace" not in r.error and "unavailable" in r.error


def test_slow_page_timeout_keeps_tab_and_warns(env):
    svc, pages, *_ = env
    TimeoutError_ = type("TimeoutError", (Exception,), {})

    def slow(url, **kw):
        raise TimeoutError_("Timeout 15000ms exceeded")
    svc._connect().contexts[0].new_page.side_effect = lambda: (lambda p: (setattr(p.goto, "side_effect", slow), p)[1])(
        MagicMock(title=MagicMock(return_value="t"), url="about:blank"))
    r = svc.open_url("https://slow.example")
    assert r["ok"] and "still loading" in r["warning"]
