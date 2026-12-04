"""Mobile-hotspot resilience: IPv4-first connect, sendMessage retry, getUpdates timeout recovery."""
import json
import socket
import urllib.error
from unittest import mock

from src.services import telegram_service as tg

TOKEN = "123456789:AAEhBP0av28vWbRYVqzcAbCdEfGhIjKlMnO"


def test_ipv4_addresses_tried_before_ipv6(monkeypatch):
    v6 = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 443, 0, 0))
    v4 = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))
    monkeypatch.setattr(tg.socket, "getaddrinfo", lambda *a, **k: [v6, v4])
    tried = []

    class FakeSock:
        def __init__(self, family, *a):
            self.family = family
        def settimeout(self, t): pass
        def setsockopt(self, *a): pass
        def close(self): pass
        def connect(self, addr):
            tried.append(self.family)
    monkeypatch.setattr(tg.socket, "socket", FakeSock)
    conn = tg._IPv4FirstHTTPSConnection("api.telegram.org", timeout=5)
    conn._context = mock.MagicMock()
    conn.connect()
    assert tried == [socket.AF_INET]  # v6 never touched when v4 works


def test_ipv6_used_only_when_no_ipv4(monkeypatch):
    v6 = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 443, 0, 0))
    monkeypatch.setattr(tg.socket, "getaddrinfo", lambda *a, **k: [v6])
    tried = []

    class FakeSock:
        def __init__(self, family, *a): self.family = family
        def settimeout(self, t): pass
        def setsockopt(self, *a): pass
        def close(self): pass
        def connect(self, addr): tried.append(self.family)
    monkeypatch.setattr(tg.socket, "socket", FakeSock)
    conn = tg._IPv4FirstHTTPSConnection("api.telegram.org", timeout=5)
    conn._context = mock.MagicMock()
    conn.connect()
    assert tried == [socket.AF_INET6]


def _ok_resp():
    resp = mock.MagicMock()
    resp.__enter__.return_value.read.return_value = json.dumps({"ok": True}).encode()
    return resp


def test_send_message_retries_timeouts_then_succeeds(monkeypatch):
    calls, sleeps = [], []

    def fake_open(req, timeout=0):
        calls.append(timeout)
        if len(calls) < 3:
            raise urllib.error.URLError(TimeoutError("timed out"))
        return _ok_resp()
    monkeypatch.setattr(tg.urllib.request, "urlopen", fake_open)
    monkeypatch.setattr(tg.time, "sleep", sleeps.append)
    assert tg.send_telegram_message("hi", token=TOKEN, chat_id="1") is True
    assert calls == [10.0] * 3 and sleeps == [0.5, 1.5]


def test_send_message_gives_up_after_two_retries(monkeypatch):
    calls = []

    def fake_open(req, timeout=0):
        calls.append(1)
        raise TimeoutError("timed out")
    monkeypatch.setattr(tg.urllib.request, "urlopen", fake_open)
    monkeypatch.setattr(tg.time, "sleep", lambda s: None)
    assert tg.send_telegram_message("hi", token=TOKEN, chat_id="1") is False
    assert len(calls) == 3


def test_http_error_not_retried(monkeypatch):
    calls = []

    def fake_open(req, timeout=0):
        calls.append(1)
        raise urllib.error.HTTPError("u", 400, "bad", {}, None)
    monkeypatch.setattr(tg.urllib.request, "urlopen", fake_open)
    monkeypatch.setattr(tg.time, "sleep", lambda s: None)
    assert tg.send_telegram_message("hi", token=TOKEN, chat_id="1") is False
    assert len(calls) == 1


def test_get_updates_timeout_recovers_quickly(monkeypatch, tmp_path):
    monkeypatch.setenv("ALTRON_DATA_DIR", str(tmp_path))
    lst = tg.TelegramRemoteListener(TOKEN, "1111")
    seen, sleeps = [], []

    def fake_open(req, timeout=0):
        seen.append((req.full_url, timeout))
        if len(seen) == 1:
            raise urllib.error.URLError(TimeoutError("timed out"))
        lst.stop()
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = b'{"ok": true, "result": []}'
        return resp
    monkeypatch.setattr(tg.urllib.request, "urlopen", fake_open)
    monkeypatch.setattr(tg.time, "sleep", sleeps.append)
    lst.run()
    assert len(seen) == 2 and sleeps == [tg.BACKOFF_STEPS[0]] and tg.BACKOFF_STEPS[0] <= 1.0
    assert all(f"timeout={tg.POLL_TIMEOUT}" in u and t == tg.POLL_TIMEOUT + 5 for u, t in seen)
    assert lst._failures == 0
