"""Every call of a turn (and of its resumes) must start with the bytes of the call before it, or nothing is read from the cache."""
import json

import pytest

from src.agent import executor as executor_mod
from src.agent.executor import LOOK_TOOL
from src.agent.memory import ACTIVE_WINDOW, SUMMARY_BATCH_SIZE, ConversationMemory
from src.agent.tools.base import ToolResult
from src.agent.vision import SCREENSHOT_PLACEHOLDER
from src.services.ai_client import apply_prompt_caching
from tests.test_history_memory import make_agent


@pytest.fixture(autouse=True)
def _data(tmp_path, monkeypatch):
    monkeypatch.setenv("ALTRON_DATA_DIR", str(tmp_path))


def _use(name, **args):
    return {"content": [{"type": "tool_use", "id": "t", "name": name, "input": args}]}


SAY = {"content": [{"type": "text", "text": "done"}]}


def _agent(tmp_path, monkeypatch, replies, memory_block="[Memory] likes tea\n"):
    """An agent that answers with ``replies`` in turn; returns it and the messages of each request, as sent."""
    ex, ai = make_agent(tmp_path, monkeypatch)
    sent, replies = [], iter(replies)

    def request(payload, **kw):
        sent.append(json.loads(json.dumps(payload["messages"])))
        reply = next(replies)
        return reply() if callable(reply) else reply
    ai.make_tool_request.side_effect = request
    monkeypatch.setattr(executor_mod.memory_store, "format_block", lambda rows: memory_block)
    return ex, sent


def _look_stub(monkeypatch, ex):
    n = {"i": 0}

    def look(params):
        n["i"] += 1
        return ToolResult(success=True, output={"message": f"Active window: 'W{n['i']}'. " + "Open applications: a, b, c. " * 20},
                          image={"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": f"PIC{n['i']}"}})
    monkeypatch.setattr(ex.registry.get(LOOK_TOOL), "handler", look)


def test_second_call_starts_with_the_first_one(tmp_path, monkeypatch):
    ex, sent = _agent(tmp_path, monkeypatch, [_use("system_info"), SAY])
    monkeypatch.setattr(ex.registry.get("system_info"), "handler", lambda p: ToolResult(True, {"cpu": 1}))
    ex._process_sync("how is the pc")
    assert "[Memory] likes tea" in sent[0][-1]["content"]
    assert sent[1][:len(sent[0])] == sent[0]


def test_a_summary_that_arrives_mid_turn_waits_for_the_next_turn(tmp_path, monkeypatch):
    ex, sent = _agent(tmp_path, monkeypatch, [])

    def late():
        ex.memory.rolling_summary = "- LATE"
        return _use("system_info")
    ex, sent = _agent(tmp_path, monkeypatch, [late, SAY, SAY])
    monkeypatch.setattr(ex.registry.get("system_info"), "handler", lambda p: ToolResult(True, {"cpu": 1}))
    ex._process_sync("how is the pc")
    assert sent[1][:len(sent[0])] == sent[0]
    ex._process_sync("and now")
    assert "- LATE" in sent[2][0]["content"]


def test_only_the_newest_look_keeps_its_text(tmp_path, monkeypatch):
    ex, sent = _agent(tmp_path, monkeypatch, [_use(LOOK_TOOL), _use(LOOK_TOOL), _use(LOOK_TOOL), SAY])
    _look_stub(monkeypatch, ex)
    ex._process_sync("what is on the screen")
    last = json.dumps(sent[-1])
    assert last.count("Open applications") == 20 and "'W3'" in last and "PIC3" in last
    assert "'W1'" not in last and "PIC2" not in last and last.count(SCREENSHOT_PLACEHOLDER.strip("[]")) == 2
    assert sent[2][:len(sent[0])] == sent[0]  # the user's message is before every picture: still cached


def test_a_look_sent_to_the_phone_keeps_that_fact(tmp_path, monkeypatch):
    ex, _ = _agent(tmp_path, monkeypatch, [])
    shot = {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "A"}}
    ex._append_tool_feedback(LOOK_TOOL, "Screenshot sent to your Telegram.", ToolResult(True, {"sent_to_telegram": True}, image=shot))
    ex._append_tool_feedback(LOOK_TOOL, "{}", ToolResult(True, {}, image=shot))
    assert "sent to your Telegram" in json.dumps(ex._messages[0].content)


def test_resume_starts_with_the_paused_turn(tmp_path, monkeypatch):
    from src.agent.approvals import ApprovalManager
    ex, sent = _agent(tmp_path, monkeypatch, [_use(LOOK_TOOL), _use("window_control", action="move", title="x", x=1, y=1), SAY, SAY])
    _look_stub(monkeypatch, ex)
    monkeypatch.setattr(ex.registry.get("window_control"), "handler", lambda p: ToolResult(True, {"message": "moved"}))
    steps = []
    ex.attach_approvals(ApprovalManager())
    ex._process_sync("look, then move it", on_step=steps.append)
    pending = ex.approvals.list_pending()
    assert len(pending) == 1, "a window action after reading the screen must ask"
    seen = len(steps)
    ex.run_approved("window_control", {"action": "move", "title": "x", "x": 1, "y": 1})
    assert len(sent) == 3 and sent[2][:len(sent[1])] == sent[1]
    assert len(steps) > seen, "a resumed turn must be logged like any other"


# --- the summary side call -----------------------------------------------------------------------------------

def test_an_empty_summary_is_not_retried_on_every_message(tmp_path):
    calls, mem = [], ConversationMemory(tmp_path / "m.json")
    mem.summarizer = lambda p, t: calls.append(t) or ""

    def add(n):
        for i in range(n):
            mem.add_message("user", f"m{i}")
            if mem._worker:
                mem._worker.join(timeout=5)
    add(ACTIVE_WINDOW + SUMMARY_BATCH_SIZE)
    assert len(calls) == 1
    add(SUMMARY_BATCH_SIZE - 1)
    assert len(calls) == 1
    add(1)
    assert len(calls) == 2 and "m0" in calls[1]  # nothing was dropped
    add(60)  # the buffer is full by now: still one try per batch
    assert len(calls) == 12


def test_summary_request_has_room_to_think_and_writes_no_cache(monkeypatch):
    from src.agent import memory
    from src.services import ai_client
    seen = {}
    monkeypatch.setattr(ai_client.usage_tracker, "check_budget", lambda: None)
    monkeypatch.setattr(ai_client.AIClient, "_dispatch_http_json", lambda self, url, h, payload, *a: seen.update(payload) or SAY)
    monkeypatch.setattr("src.config.settings.get_config_value", lambda *k, default="", **kw: default)
    assert memory.haiku_summarizer("", "user: hi") == "done"
    assert seen["max_tokens"] >= 1024 and "cache_control" not in json.dumps(seen["messages"])


def test_tool_loop_still_marks_its_last_message():
    out = apply_prompt_caching({"tools": [{"name": "a"}], "messages": [{"role": "user", "content": "hi"}]})
    assert "cache_control" in json.dumps(out["messages"])


def test_the_message_before_the_newest_picture_is_a_breakpoint_too():
    pic = lambda: {"role": "user", "content": [{"type": "image", "source": {}}, {"type": "text", "text": "look"}]}
    text = lambda t: {"role": "user", "content": t}
    msgs = [text("a"), pic(), text("b"), pic(), text("c"), text("d")]
    out = apply_prompt_caching({"system": "s", "tools": [{"name": "a"}], "messages": msgs})
    assert [i for i, m in enumerate(out["messages"]) if "cache_control" in json.dumps(m)] == [2, 5]
    assert json.dumps(out).count("cache_control") == 4  # the most the API accepts
    assert "cache_control" not in json.dumps(msgs)
    first = apply_prompt_caching({"tools": [{"name": "a"}], "messages": [pic()]})["messages"]
    assert json.dumps(first).count("cache_control") == 1
