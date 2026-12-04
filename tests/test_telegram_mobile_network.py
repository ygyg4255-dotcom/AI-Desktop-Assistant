"""Mobile-hotspot resilience: IPv4-first connect, sendMessage retry, getUpdates timeout recovery."""
import json
import urllib.error
import urllib.request
from unittest import mock

import pytest

from src.services import telegram_service as tg

TOKEN = "123456789:AAEhBP0av28vWbRYVqzcAbCdEfGhIjKlMnO"


def test_session_is_pooled_ipv4_with_connect_retries():
    s = tg._session()
    assert s is tg._session()  # one keep-alive pool for every call
    ad = s.get_adapter("https://api.telegram.org/x")
    assert ad.max_retries.connect == tg.CONNECT_RETRIES and ad.max_retries.read == 0
    assert ad.poolmanager.connection_pool_kw["source_address"] == ("0.0.0.0", 0)


def _req(url="https://api.telegram.org/botT/getMe"):
    return urllib.request.Request(url)


def test_session_open_uses_short_connect_timeout():
    r = mock.Mock(status_code=200, content=b'{"ok": true}')
    with mock.patch.object(tg.requests.Session, "request", return_value=r) as m:
        with tg._session_open(_req(), 7) as resp:
            assert json.loads(resp.read())["ok"]
    assert m.call_args.kwargs["timeout"] == (tg.CONNECT_TIMEOUT, 7)


def test_session_open_maps_errors_without_leaking_url():
    with mock.patch.object(tg.requests.Session, "request", side_effect=tg.requests.ConnectTimeout("botSECRET")):
        with pytest.raises(TimeoutError):
            tg._session_open(_req(), 5)
    with mock.patch.object(tg.requests.Session, "request", side_effect=tg.requests.ConnectionError("botSECRET")):
        with pytest.raises(urllib.error.URLError) as ei:
            tg._session_open(_req(), 5)
    assert "SECRET" not in str(ei.value)
    r = mock.Mock(status_code=409, reason="Conflict", content=b"{}")
    with mock.patch.object(tg.requests.Session, "request", return_value=r):
        with pytest.raises(urllib.error.HTTPError) as ei:
            tg._session_open(_req(), 5)
    assert ei.value.code == 409 and ei.value.read() == b"{}"


def test_send_chat_action_short_timeout_and_skipped_while_busy(monkeypatch):
    seen = []
    monkeypatch.setattr(tg.urllib.request, "urlopen", lambda req, timeout=0: (seen.append(timeout), _ok_resp())[1])
    api = tg.TelegramBotApi(TOKEN)
    assert api.call("sendChatAction", {"chat_id": "1", "action": "typing"}) == {"ok": True}
    assert seen == [tg.ACTION_TIMEOUT]
    with tg._ACTION_LOCK:  # another action in flight: skipped, no request
        assert api.call("sendChatAction", {"chat_id": "1"}) == {"ok": False}
    assert seen == [tg.ACTION_TIMEOUT]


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
