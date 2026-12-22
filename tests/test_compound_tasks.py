"""Compound requests run every step; an approval mid-task resumes the rest."""
import json
from unittest.mock import MagicMock

import pytest

import src.agent.executor as executor_mod
from src.agent import memory_store
from src.agent.approvals import ApprovalManager
from src.agent.executor import AgentExecutor
from src.agent.memory import ConversationMemory
from src.agent.tools import Tool, ToolCategory, ToolParameter, ToolResult
from src.services import usage_tracker

MSG = "close WhatsApp, hide your window, and send me a screenshot"


def _tu(i, name, args=None):
    return {"content": [{"type": "tool_use", "id": f"t{i}", "name": name, "input": args or {}}]}


def _text(t):
    return {"content": [{"type": "text", "text": t}]}


def _tool(name, calls, gated=False, result=None):
    def handler(params, approved=False):
        if gated and not approved:
            return ToolResult(success=False, output=None, requires_permission=True, permission_message="needs PIN")
        calls.append(name)
        return result or ToolResult(success=True, output={"message": f"{name} done"})
    return Tool(name=name, description="t", category=ToolCategory.UTILITY, parameters=[],
                handler=handler, requires_permission=gated)


@pytest.fixture
def make_agent(monkeypatch, tmp_path):
    monkeypatch.setattr(executor_mod, "update_hud_status", lambda *a, **k: None)

    def make(gated_name=None):
        ex = AgentExecutor(ai_client=MagicMock(), database=None,
                           approvals=ApprovalManager(dispatch=lambda fn: fn()),
                           memory=ConversationMemory(memory_file=tmp_path / "memory.json"))
        ex.calls = []
        for n in ("app_close", "window_hide", "capture_and_inspect_screen"):
            ex.registry.register(_tool(n, ex.calls, gated=(n == gated_name)))
        return ex
    return make


def _approve(ex):
    (req,) = ex.approvals.list_pending()
    ex.approvals.resolve(req["id"], True, "hud", req["args_hash"])  # dispatch is inline


def test_three_step_task_runs_all_tools_then_one_summary(make_agent):
    ex = make_agent()
    ex._ai_client.make_tool_request.side_effect = [
        _tu(1, "app_close"), _tu(2, "window_hide"), _tu(3, "capture_and_inspect_screen"),
        _text("Closed WhatsApp, hid the window and sent the screenshot."),
    ]
    resp = ex._process_sync(MSG)
    assert ex.calls == ["app_close", "window_hide", "capture_and_inspect_screen"]
    assert resp.tools_used == ex.calls
    assert "screenshot" in resp.content


def test_approved_step_resumes_remaining_steps(make_agent):
    ex = make_agent(gated_name="window_hide")
    ex._ai_client.make_tool_request.side_effect = [
        _tu(1, "app_close"), _tu(2, "window_hide"),
        # after approval the loop resumes:
        _tu(3, "capture_and_inspect_screen"), _text("All three steps done."),
    ]
    done = []
    ex.on_resume_complete = lambda res, origin: done.append(res.content)

    resp = ex._process_sync(MSG)
    assert resp.error == "awaiting approval" and ex.calls == ["app_close"]

    (req,) = ex.approvals.list_pending()
    ex.approvals.resolve(req["id"], True, "hud", req["args_hash"])  # dispatch is inline

    assert ex.calls == ["app_close", "window_hide", "capture_and_inspect_screen"]
    assert done == ["All three steps done."]
    # the resumed turn was told what already ran, so it does not repeat step 1
    resumed = ex._ai_client.make_tool_request.call_args_list[2].args[0]["messages"][-1]["content"]
    assert "app_close ok" in str(resumed)


def test_resumed_turn_keeps_the_paused_turns_context(make_agent, tmp_path):
    """After the approval the model still sees what it read and wrote, even if another turn ran in between."""
    ex = make_agent()
    for name, text in (("clipboard_manager", "CLIP-TEXT"), ("web_search", "SEARCH-BODY")):
        ex.registry.register(_tool(name, ex.calls, result=ToolResult(success=True, output={"text": text})))
    args = {"path": str(tmp_path / "notes.txt"), "content": "WRITTEN-TEXT"}
    ex._ai_client.make_tool_request.side_effect = [
        _tu(1, "clipboard_manager"), _tu(2, "web_search"), _tu(3, "file_write", args),
        _text("Unrelated."),  # the other turn, which resets the per-turn flags
        _text("Saved."),
    ]
    ex._process_sync(MSG)
    ex._process_sync("tell me something")
    _approve(ex)

    assert (tmp_path / "notes.txt").read_text() == "WRITTEN-TEXT"
    sent = json.dumps(ex._ai_client.make_tool_request.call_args.args[0]["messages"])
    missing = [t for t in ("CLIP-TEXT", "SEARCH-BODY", "WRITTEN-TEXT", "bytes_written") if t not in sent]
    assert not missing
    assert ex._turn_tainted and ex._turn_untrusted and ex._turn_private and ex._turn_private_read
    on_disk = b"".join(f.read_bytes() for f in tmp_path.rglob("*") if f.is_file())
    assert b"SEARCH-BODY" not in on_disk and b"CLIP-TEXT" not in on_disk  # the snapshot lives in RAM only


def test_failed_approved_step_is_counted_and_remembered_as_failed(make_agent):
    """The approved call runs just before the resumed turn starts, so its failure used to be recorded nowhere."""
    ex = make_agent()
    ex.registry.register(_tool("window_hide", ex.calls, gated=True,
                               result=ToolResult(success=False, output=None, error="no such window")))
    ex._ai_client.make_tool_request.side_effect = [
        _tu(1, "app_close"), _tu(2, "window_hide"),
        _tu(3, "app_close"), _text("Unrelated."),  # another turn runs while the approval waits
        _tu(4, "capture_and_inspect_screen"), _text("The window could not be hidden."),
    ]
    ex._process_sync(MSG)
    ex._process_sync("tell me something")
    _approve(ex)

    turn = usage_tracker._load()["turns"][-1]
    assert (turn["tool_calls"], turn["tool_failures"]) == (2, 1)  # the approved step and the screenshot
    outcomes = [m["text"] for m in memory_store.get_store().list() if m["kind"] == "outcome"]
    assert f'"{MSG}" -> app_close, window_hide, capture_and_inspect_screen: failed' in outcomes


def test_second_approval_in_a_resumed_turn_resumes_too(make_agent):
    ex = make_agent()
    for name in ("first_write", "second_write"):
        ex.registry.register(_tool(name, ex.calls, gated=True))
    ex._ai_client.make_tool_request.side_effect = [
        _tu(1, "app_close"), _tu(2, "first_write"), _tu(3, "second_write"), _text("Both saved.")]
    replies = []
    ex.on_resume_complete = lambda res, origin: replies.append(res.content)
    ex._process_sync("tidy up")  # nothing in the wording says there are several steps
    _approve(ex)
    _approve(ex)
    assert ex.calls == ["app_close", "first_write", "second_write"]
    assert replies[-1] == "Both saved."


def test_forget_everything_drops_a_paused_turn(make_agent):
    ex = make_agent(gated_name="window_hide")
    ex._ai_client.make_tool_request.side_effect = [_tu(1, "app_close"), _tu(2, "window_hide"), _text("Resumed.")]
    ex._process_sync(MSG)
    ex.clear_history()
    _approve(ex)
    assert ex.calls == ["app_close", "window_hide"]  # what the user approved still runs
    assert ex._ai_client.make_tool_request.call_count == 2  # the forgotten request is not picked up again


def test_concurrent_requests_are_serialized(make_agent):
    """Voice + Telegram firing together must not interleave or overwrite each other's per-turn state."""
    import threading
    import time

    ex = make_agent()
    active, peak, seen = [0], [0], {}
    lock = threading.Lock()

    def model(*args, **kwargs):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        origin = ex._origin
        time.sleep(0.15)  # long enough for the other request to start if nothing serialized them
        seen[origin] = ex._origin  # a racing turn would have overwritten _origin by now
        with lock:
            active[0] -= 1
        return _text(f"reply for {origin}")

    ex._ai_client.make_tool_request.side_effect = model
    f1 = ex.process("first", origin="voice")
    f2 = ex.process("second", origin="telegram")
    r1, r2 = f1.result(timeout=10), f2.result(timeout=10)

    assert peak[0] == 1
    assert seen == {"voice": "voice", "telegram": "telegram"}
    assert "voice" in r1.content and "telegram" in r2.content
