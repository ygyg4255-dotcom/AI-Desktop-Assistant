"""Stage 3B: Gmail re-auth, Telegram dedupe/chunking, camera recovery, search hygiene (all mocked)."""
import os
import sys
import urllib.error
from unittest import mock

import numpy as np
import pytest

from src.agent import tools as T
from src.services import gmail_service, telegram_service as tg
from src.services.camera_service import CameraService, CameraServiceError

TOKEN = "123456789:AAEhBP0av28vWbRYVqzcAbCdEfGhIjKlMnO"


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("ALTRON_DATA_DIR", str(tmp_path))
    return tmp_path


# ---- Gmail
class RefreshError(Exception):  # same class name google.auth raises
    pass


def _creds_modules(monkeypatch, refresh_exc):
    creds = mock.Mock(valid=False, expired=True, refresh_token="r")
    creds.refresh.side_effect = refresh_exc
    cred_cls = mock.Mock()
    cred_cls.from_authorized_user_info.return_value = creds
    monkeypatch.setitem(sys.modules, "google.oauth2.credentials", mock.Mock(Credentials=cred_cls))
    monkeypatch.setitem(sys.modules, "google.auth.transport.requests", mock.Mock(Request=mock.Mock()))
    monkeypatch.setattr(gmail_service, "_migrate_legacy", lambda: None)
    monkeypatch.setattr(gmail_service, "_unseal", lambda v: "{}")
    tok = gmail_service.token_file()
    tok.parent.mkdir(parents=True, exist_ok=True)
    tok.write_text("x", encoding="utf-8")


def test_gmail_revoked_token_gives_reauth_hint(monkeypatch):
    _creds_modules(monkeypatch, RefreshError("invalid_grant: secret-detail"))
    with pytest.raises(gmail_service.GmailError) as e:
        gmail_service._credentials()
    assert "Re-authorize" in str(e.value) and "secret-detail" not in str(e.value)


def test_gmail_network_failure_on_refresh_is_not_reauth(monkeypatch):
    _creds_modules(monkeypatch, OSError("boom"))
    with pytest.raises(gmail_service.GmailError, match="internet"):
        gmail_service._credentials()


def test_gmail_missing_token_hint(monkeypatch):
    monkeypatch.setitem(sys.modules, "google.oauth2.credentials", mock.Mock())
    monkeypatch.setitem(sys.modules, "google.auth.transport.requests", mock.Mock())
    monkeypatch.setattr(gmail_service, "_migrate_legacy", lambda: None)
    with pytest.raises(gmail_service.GmailError, match="Re-authorize"):
        gmail_service._credentials()


def test_gmail_empty_body_is_clean():
    api = mock.MagicMock()
    api.users.return_value.messages.return_value.get.return_value.execute.return_value = {
        "id": "m", "payload": {"headers": []}}
    out = gmail_service.GmailService(api).read_message("m")
    assert "(empty message body)" in out["body"]


# ---- Telegram
def _listener(updates, seen):
    w = tg.TelegramRemoteListener(bot_token=TOKEN, allowed_chat_id="1")
    resp = mock.MagicMock()
    resp.__enter__.return_value.read.return_value = (
        '{"ok": true, "result": %s}' % __import__("json").dumps(updates)).encode()

    calls = []

    def fake_open(*a, **k):
        calls.append(1)
        if len(calls) > 1:  # stop on the second poll, after the first batch is fully handled
            w._is_running = False
            resp.__enter__.return_value.read.return_value = b'{"ok": true, "result": []}'
        return resp
    w.remote_command_received.connect(seen.append)
    return w, fake_open


def test_duplicate_update_id_is_processed_once():
    seen = []
    ups = [{"update_id": 5, "message": {"chat": {"id": 1}, "from": {"id": 1}, "text": "hi"}},
           {"update_id": 5, "message": {"chat": {"id": 1}, "from": {"id": 1}, "text": "hi"}},
           {"update_id": 4, "message": {"chat": {"id": 1}, "from": {"id": 1}, "text": "old"}}]
    w, fake_open = _listener(ups, seen)
    with mock.patch.object(tg.urllib.request, "urlopen", fake_open):
        w.run()
    assert seen == ["hi"] and w._offset == 6


def test_not_ok_response_backs_off_without_hammering():
    w = tg.TelegramRemoteListener(bot_token=TOKEN, allowed_chat_id="1")
    resp = mock.MagicMock()
    resp.__enter__.return_value.read.return_value = b'{"ok": false, "error_code": 429}'
    sleeps = []

    def fake_sleep(s):
        sleeps.append(s)
        w._is_running = False
    with mock.patch.object(tg.urllib.request, "urlopen", return_value=resp), \
            mock.patch.object(tg.time, "sleep", fake_sleep):
        w.run()
    assert sleeps == [tg.BACKOFF_STEPS[0]] and w._failures == 1


def test_long_message_chunked_under_limit():
    text = ("word " * 3000).strip()
    chunks = tg.chunk_message(text)
    assert len(chunks) > 1 and all(len(c) <= 4096 for c in chunks)
    assert " ".join(chunks).split() == text.split()
    assert tg.chunk_message("") == [] and tg.chunk_message("x" * 9000, 4000)[0] == "x" * 4000


# ---- Camera
class Cap:
    def __init__(self, opened=True):
        self.opened = opened

    def isOpened(self):
        return self.opened

    def read(self):
        return True, np.zeros((10, 10, 3), np.uint8)

    def release(self):
        pass


@pytest.fixture
def cv2(monkeypatch):
    m = mock.MagicMock()
    m.cvtColor.side_effect = lambda f, c: f
    m.cap = Cap(opened=False)
    m.VideoCapture.side_effect = lambda *a, **k: m.cap
    monkeypatch.setitem(sys.modules, "cv2", m)
    return m


def test_camera_busy_reports_error_then_recovers(cv2):
    svc = CameraService(fps=500, snapshot_interval=0.0)
    assert svc.start() is False and "in use" in svc.last_error and not svc.is_running
    with pytest.raises(CameraServiceError):
        svc.get_latest_jpeg()
    cv2.cap = Cap(opened=True)  # device freed / replugged
    try:
        assert svc.start() is True and svc.last_error == "" and svc.get_latest_jpeg()
    finally:
        svc.stop()


def test_camera_corrupt_frame_is_structured_error(cv2, monkeypatch):
    cv2.cap = Cap(opened=True)
    svc = CameraService(fps=500, snapshot_interval=0.0)
    svc.start()
    try:
        svc.wait_for_frame()
        monkeypatch.setattr("src.services.camera_service._frame_to_jpeg", mock.Mock(side_effect=ValueError("bad")))
        with pytest.raises(CameraServiceError, match="unreadable"):
            svc.get_latest_jpeg()
    finally:
        svc.stop()


def test_camera_start_tool_reports_busy(cv2):
    svc = CameraService()
    with mock.patch.object(T, "get_camera_service", return_value=svc):
        r = T.handle_camera_start({})
    assert not r.success and "in use" in r.error


# ---- Search
def _http(code):
    return urllib.error.HTTPError("http://x", code, "m", {}, None)


@pytest.mark.parametrize("exc,needle", [(_http(429), "rate-limiting"), (_http(503), "unavailable"),
                                        (TimeoutError(), "timed out"), (OSError("x"), "failed")])
def test_web_search_errors_are_structured(exc, needle):
    with mock.patch.object(T.web_search_service, "search", side_effect=exc):
        r = T.handle_web_search({"query": "cats"})
    assert not r.success and needle in r.error


def test_web_search_empty_query():
    r = T.handle_web_search({"query": "  "})
    assert not r.success and "query" in r.error


def test_file_search_empty_query_rejected(tmp_path):
    assert not T.handle_file_search({"query": "", "directory": str(tmp_path)}).success


def test_file_search_survives_permission_denied_folder(tmp_path):
    (tmp_path / "locked").mkdir()
    (tmp_path / "zz").mkdir()
    (tmp_path / "zz" / "target.txt").write_text("x")
    real = os.scandir

    def scandir(p="."):
        if str(p).endswith("locked"):
            raise PermissionError("denied")
        return real(p)
    with mock.patch.object(os, "scandir", scandir):
        r = T.handle_file_search({"query": "target", "directory": str(tmp_path)})
    assert r.success and r.output["count"] == 1
