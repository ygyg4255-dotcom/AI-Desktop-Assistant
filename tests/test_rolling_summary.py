"""Batch-triggered rolling summary: trigger rules, cap, cache-safe injection, fail-open, clear."""
import pytest

from src.agent.memory import ACTIVE_WINDOW, MAX_SUMMARY_CHARS, SUMMARY_BATCH_SIZE, ConversationMemory
from tests.test_history_memory import make_agent


@pytest.fixture(autouse=True)
def _data(tmp_path, monkeypatch):
    monkeypatch.setenv("ALTRON_DATA_DIR", str(tmp_path))


def _mem(tmp_path, summarizer):
    m = ConversationMemory(tmp_path / "m.json")
    m.summarizer = summarizer
    return m


def _fill(m, n):
    for i in range(n):
        m.add_message("user", f"msg {i}")
    if m._worker:
        m._worker.join(timeout=5)


def test_no_summarization_within_window(tmp_path):
    calls = []
    m = _mem(tmp_path, lambda p, t: calls.append(t) or "x")
    _fill(m, ACTIVE_WINDOW)
    assert not calls and m.rolling_summary == ""


def test_batch_threshold_triggers_and_caps(tmp_path):
    calls = []
    m = _mem(tmp_path, lambda p, t: calls.append((p, t)) or "- " + "a" * 2000)
    _fill(m, ACTIVE_WINDOW + SUMMARY_BATCH_SIZE - 1)
    assert not calls  # one short of a batch
    _fill(m, 1)
    assert len(calls) == 1 and "msg 0" in calls[0][1]
    assert 0 < len(m.rolling_summary) <= MAX_SUMMARY_CHARS


def test_failure_fails_open_and_keeps_summary(tmp_path, caplog):
    def boom(p, t):
        raise TimeoutError("slow")

    m = _mem(tmp_path, boom)
    m.rolling_summary = "- old"
    _fill(m, ACTIVE_WINDOW + SUMMARY_BATCH_SIZE)
    assert m.rolling_summary == "- old"
    assert "Rolling summary failed" in caplog.text


def test_clear_resets_summary(tmp_path):
    m = _mem(tmp_path, lambda p, t: "- s")
    _fill(m, ACTIVE_WINDOW + SUMMARY_BATCH_SIZE)
    assert m.rolling_summary
    m.clear()
    assert m.rolling_summary == "" and m._pending == []


def test_summary_in_payload_but_system_prompt_untouched(tmp_path, monkeypatch):
    ex, ai = make_agent(tmp_path, monkeypatch)
    ai.make_tool_request.return_value = {"content": [{"type": "text", "text": "ok"}]}
    ex._process_sync("first")
    base_system = ai.make_tool_request.call_args[0][0]["system"]
    ex.memory.rolling_summary = "- topic: SUMMARY-MARK"
    ex._process_sync("second")
    payload = ai.make_tool_request.call_args[0][0]
    assert "SUMMARY-MARK" not in str(payload["system"])
    assert payload["system"] == base_system
    assert "SUMMARY-MARK" in payload["messages"][0]["content"]


def test_chat_without_a_summarizer_is_never_kept_for_a_later_one(tmp_path):
    """A local model's chat must not reach the Claude summarizer, not even after switching back to Claude."""
    calls = []
    m = _mem(tmp_path, None)
    _fill(m, ACTIVE_WINDOW + SUMMARY_BATCH_SIZE * 2)
    assert m._pending == []
    m.summarizer = lambda p, t: calls.append(t) or "- s"
    _fill(m, 1)
    assert not calls


@pytest.mark.parametrize("provider,on", [("anthropic", True), ("ollama", False), ("custom", False), ("openai", False)])
def test_claude_summarizer_runs_only_for_claude_chats(provider, on):
    import main
    from src.agent.memory import haiku_summarizer
    assert main.summarizer_for(provider) is (haiku_summarizer if on else None)
