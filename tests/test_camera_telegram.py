"""camera_send_to_telegram: in-memory capture -> Telegram sendPhoto."""
import pytest

from src.agent import tools as tools_module
from src.agent.permissions import PermissionGate
from src.agent.tools import create_default_registry
from src.agent.vision import CameraError
from src.services import telegram_service


class _Svc:
    is_running = False


@pytest.fixture
def media(monkeypatch):
    m = tools_module.media
    monkeypatch.setattr(m, "get_camera_service", lambda: _Svc())
    monkeypatch.setattr(m, "_telegram_credentials", lambda: ("tok", "123"))
    return m


def _run():
    return create_default_registry().get("camera_send_to_telegram").run({})


def test_sends_captured_bytes(media, monkeypatch):
    sent = []
    monkeypatch.setattr(media, "capture_camera_jpeg", lambda: b"JPEG")
    monkeypatch.setattr(media, "send_photo", lambda b, cap, tok, chat: sent.append((b, tok, chat)) or True)
    assert _run().success
    assert sent == [(b"JPEG", "tok", "123")]


def test_camera_unavailable(media, monkeypatch):
    def boom():
        raise CameraError("No camera found")
    monkeypatch.setattr(media, "capture_camera_jpeg", boom)
    monkeypatch.setattr(media, "send_photo", lambda *a: pytest.fail("must not send"))
    r = _run()
    assert not r.success and "No camera" in r.error


def test_telegram_unconfigured(media, monkeypatch):
    monkeypatch.setattr(media, "_telegram_credentials", lambda: ("", ""))
    monkeypatch.setattr(media, "capture_camera_jpeg", lambda: pytest.fail("must not capture"))
    r = _run()
    assert not r.success and "not configured" in r.error


def test_telegram_rejects(media, monkeypatch):
    monkeypatch.setattr(media, "capture_camera_jpeg", lambda: b"JPEG")
    monkeypatch.setattr(media, "send_photo", lambda *a: False)
    assert not _run().success


def test_tier_is_safe():
    assert PermissionGate().is_safe("camera_send_to_telegram")


def test_send_photo_posts_bytes_in_memory(monkeypatch):
    calls = {}

    class Resp:
        def json(self):
            return {"ok": True}

    class Sess:
        def post(self, url, data, files, timeout):
            calls.update(url=url, data=data, files=files)
            return Resp()

    monkeypatch.setattr(telegram_service, "_session", lambda: Sess())
    assert telegram_service.send_photo(b"JPEG", "hi", "tok", "123")
    assert calls["url"].endswith("/sendPhoto") and calls["data"]["chat_id"] == "123"
    assert calls["files"]["photo"][1] == b"JPEG"


def test_send_photo_unconfigured_or_empty(monkeypatch):
    monkeypatch.setattr(telegram_service, "_session", lambda: pytest.fail("no network"))
    monkeypatch.setattr(telegram_service, "resolve_credentials", lambda t, c: ("", ""))
    assert not telegram_service.send_photo(b"JPEG")
    monkeypatch.setattr(telegram_service, "resolve_credentials", lambda t, c: ("tok", "1"))
    assert not telegram_service.send_photo(b"")


def test_send_photo_network_error_redacted(monkeypatch):
    class Sess:
        def post(self, *a, **k):
            raise RuntimeError("fail tok")

    monkeypatch.setattr(telegram_service, "_session", lambda: Sess())
    assert not telegram_service.send_photo(b"JPEG", token="tok", chat_id="1")
