"""Cleanup batch: provider usage logging, L1 voice latency, lockdown snapshot cleanup, memory approval previews."""
import json
from unittest.mock import MagicMock

import pytest

from src.agent import executor as executor_mod
from src.agent.executor import AgentExecutor, CHANNEL_VOICE
from src.agent.memory import ConversationMemory
from src.services import lockdown_service as ls
from src.services import openai_compat as oc
from src.services import usage_tracker
from src.services.model_router import ModelRouter


class _Resp:
    def __init__(self, lines):
        self._lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._lines[0]

    def __iter__(self):
        return iter(self._lines)


def _client(monkeypatch, resp):
    calls = []
    monkeypatch.setattr(oc, "log_usage", lambda usage, model="": calls.append((usage, model)))
    c = oc.OpenAICompatClient("openai", "", "k", "gpt-test")
    monkeypatch.setattr(c, "_open", lambda *a, **k: resp)
    return c, calls


def test_compat_nonstreaming_logs_usage_with_model(monkeypatch):
    body = json.dumps({"model": "gpt-test-0613", "choices": [{"message": {"content": "hi"}}],
                       "usage": {"prompt_tokens": 7, "completion_tokens": 3}}).encode()
    c, calls = _client(monkeypatch, _Resp([body]))
    c.make_tool_request({"messages": []})
    assert calls == [({"input_tokens": 7, "output_tokens": 3}, "gpt-test-0613")]


def test_compat_streaming_logs_zero_when_provider_omits_usage(monkeypatch):
    lines = [b'data: {"choices":[{"delta":{"content":"hi"}}]}', b"data: [DONE]"]
    c, calls = _client(monkeypatch, _Resp(lines))
    c.stream_tool_request({"messages": []})
    assert calls == [({"input_tokens": 0, "output_tokens": 0}, "gpt-test")]


def test_compat_streaming_logs_reported_usage(monkeypatch):
    lines = [b'data: {"choices":[{"delta":{"content":"hi"}}]}',
             b'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":2}}', b"data: [DONE]"]
    c, calls = _client(monkeypatch, _Resp(lines))
    c.stream_tool_request({"messages": []})
    assert calls[0][0] == {"input_tokens": 5, "output_tokens": 2}


def test_router_active_model_is_provider_model():
    anth = MagicMock()
    anth._model = "claude-x"
    r = ModelRouter(anth, "anthropic")
    assert r.active_model == "claude-x"
    r._compat = oc.OpenAICompatClient("openai", "", "k", "gpt-4o")
    assert r.active_model == "gpt-4o" and r._model == "claude-x"


@pytest.fixture
def ex(tmp_path, monkeypatch):
    monkeypatch.setenv("ALTRON_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(executor_mod, "update_hud_status", lambda *a, **k: None)
    ai = MagicMock()
    ai._model, ai.active_model, ai.provider = "claude-x", "gpt-4o", "openai"
    ai.make_tool_request.return_value = {"content": [{"type": "text", "text": "ok"}]}
    return AgentExecutor(ai_client=ai, database=None, memory=ConversationMemory(memory_file=tmp_path / "m.json"))


def _last_turn():
    return usage_tracker._load()["turns"][-1]


def test_turn_records_active_provider_model(ex):
    ex._process_sync("tell me a story about dragons")
    assert _last_turn()["model"] == "gpt-4o"


def test_l1_voice_turn_records_latency(ex, monkeypatch):
    monkeypatch.setattr(executor_mod, "match_local_intent",
                        lambda *a, **k: {"tool_name": None, "tool_input": {}, "confirmation": "It is noon."})
    usage_tracker.mark_stt_done()
    ex._process_sync("what time is it", origin=CHANNEL_VOICE)
    t = _last_turn()
    assert t["level_label"] == "L1" and t["voice_latency_ms"] is not None


def test_lockdown_snapshot_removed_after_send(tmp_path, monkeypatch):
    snap = tmp_path / "snap.jpg"
    snap.write_bytes(b"x")
    monkeypatch.setattr(ls, "_capture_photo", lambda: str(snap))
    monkeypatch.setattr(ls, "_send_photo", lambda p, c: True)
    ls.LockdownService(clock=lambda: 0.0)._on_input()
    assert not snap.exists()


def test_lockdown_snapshot_removed_when_upload_raises(tmp_path, monkeypatch):
    snap = tmp_path / "snap.jpg"
    snap.write_bytes(b"x")
    monkeypatch.setattr(ls, "_capture_photo", lambda: str(snap))
    monkeypatch.setattr(ls, "_send_photo", MagicMock(side_effect=RuntimeError("boom")))
    ls.LockdownService(clock=lambda: 0.0)._on_input()
    assert not snap.exists()
