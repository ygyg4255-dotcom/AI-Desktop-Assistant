"""Ephemeral Telegram messages survive a restart: persisted ids (never the text), swept on startup/shutdown."""
import json
import time

from src.services import telegram_service as ts


class FakeApi:
    def __init__(self, ok=True, description=""):
        self.calls, self.ok, self.description = [], ok, description

    def call(self, method, payload):
        self.calls.append((method, payload))
        return {"ok": self.ok, "description": self.description, "result": {"message_id": 5}}


class FakeTimer:
    made = []

    def __init__(self, interval, fn, args=()):
        self.interval, self.fn, self.args, self.daemon = interval, fn, args, False
        FakeTimer.made.append(self)

    def start(self):
        pass


def _records():
    return json.loads(ts._eph_file().read_text(encoding="utf-8"))


def _setup(monkeypatch):
    FakeTimer.made = []
    monkeypatch.setattr(ts.threading, "Timer", FakeTimer)


def test_send_persists_ids_without_secret_and_delete_removes_record(monkeypatch):
    _setup(monkeypatch)
    api = FakeApi()
    monkeypatch.setattr(ts, "resolve_credentials", lambda *a, **k: ("TOKEN", "42"))
    monkeypatch.setattr(ts.TelegramBotApi, "call", lambda self, m, p: api.call(m, p))

    assert ts.send_ephemeral_secret("hunter2 pass", ttl_seconds=60)
    raw = ts._eph_file().read_text(encoding="utf-8")
    assert "hunter2" not in raw and "TOKEN" not in raw
    (rec,) = _records()
    assert rec["chat_id"] == "42" and rec["message_id"] == 5 and rec["delete_at"] > time.time()

    t = FakeTimer.made[0]
    t.fn(*t.args)
    assert _records() == []


def test_failed_delete_keeps_record_for_retry(monkeypatch):
    ts._eph_add("42", 5, time.time() - 1)
    assert ts._delete_ephemeral(FakeApi(ok=False), "42", 5) is False
    assert len(_records()) == 1
    assert ts._delete_ephemeral(FakeApi(ok=False, description="Bad Request: message to delete not found"), "42", 5)
    assert _records() == []


def test_startup_sweep_deletes_overdue_and_reschedules_unexpired(monkeypatch):
    _setup(monkeypatch)
    now = time.time()
    ts._eph_add("42", 1, now - 10)    # overdue
    ts._eph_add("42", 2, now + 40)    # still within TTL
    api = FakeApi()

    assert ts.sweep_ephemeral_messages(api) == 2

    assert api.calls == [("deleteMessage", {"chat_id": "42", "message_id": 1})]
    assert [r["message_id"] for r in _records()] == [2]
    (t,) = FakeTimer.made
    assert 30 < t.interval <= 40 and t.args[1:] == ("42", 2)
    t.fn(*t.args)  # timer fires -> deletes and clears the last record
    assert api.calls[-1] == ("deleteMessage", {"chat_id": "42", "message_id": 2})
    assert _records() == []


def test_shutdown_sweep_deletes_overdue_only_and_does_not_schedule(monkeypatch):
    _setup(monkeypatch)
    ts._eph_add("42", 1, time.time() - 1)
    ts._eph_add("42", 2, time.time() + 40)
    api = FakeApi()
    ts.sweep_ephemeral_messages(api, reschedule=False)
    assert len(api.calls) == 1 and FakeTimer.made == []
    assert [r["message_id"] for r in _records()] == [2]


def test_sweep_with_no_records_makes_no_calls(monkeypatch):
    api = FakeApi()
    assert ts.sweep_ephemeral_messages(api) == 0 and api.calls == []
