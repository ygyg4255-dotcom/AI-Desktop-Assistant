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


def _screen_then(make_agent, *steps):
    """A turn that reads the screen (untrusted), then plans ``steps``; every tool is an ungated fake."""
    ex = make_agent()
    for name in {n for n in steps if n != "capture_and_inspect_screen"}:
        ex.registry.register(_tool(name, ex.calls))
    ex._ai_client.make_tool_request.side_effect = [
        _tu(i, n) for i, n in enumerate(("capture_and_inspect_screen", *steps))] + [_text("Done."), _text("Done.")]  # the 2nd: after the look
    ex._process_sync(MSG)
    return ex


def test_one_approval_covers_the_untrusted_content_already_read(make_agent):
    """Telegram log 2026-12-22: click, type and the final screenshot each asked for a PIN over one screenshot."""
    ex = _screen_then(make_agent, "gui_click", "gui_type", "capture_and_inspect_screen", "gui_click")
    assert ex.calls == ["capture_and_inspect_screen"]
    _approve(ex)
    assert ex.calls == ["capture_and_inspect_screen", "gui_click", "gui_type", "capture_and_inspect_screen"]
    assert [p["tool"] for p in ex.approvals.list_pending()] == ["gui_click"]  # the new screenshot asks again
    assert ex._turn_untrusted  # the turn itself is still untrusted


@pytest.mark.parametrize("tool", ["open_url", "terminal_execute", "claude_code_run"])
def test_resumed_turn_still_asks_before_running_code_or_opening_a_url(make_agent, tool):
    ex = _screen_then(make_agent, "gui_click", tool)
    _approve(ex)
    assert tool not in ex.calls and [p["tool"] for p in ex.approvals.list_pending()] == [tool]


def test_approving_a_step_that_reads_new_content_does_not_cover_the_next_one(make_agent):
    ex = _screen_then(make_agent, "clipboard_manager", "gui_type")
    _approve(ex)
    assert "gui_type" not in ex.calls and [p["tool"] for p in ex.approvals.list_pending()] == ["gui_type"]


def test_untrusted_approval_does_not_leak_into_the_next_turn(make_agent):
    ex = _screen_then(make_agent, "gui_click", "gui_type")
    _approve(ex)
    assert ex.calls[-2:] == ["gui_type", "capture_and_inspect_screen"]  # the last step is checked before the reply
    ex._ai_client.make_tool_request.side_effect = [_tu(1, "capture_and_inspect_screen"), _tu(2, "gui_type")]
    ex._process_sync(MSG)
    assert ex.calls[-1] == "capture_and_inspect_screen"
    assert [p["tool"] for p in ex.approvals.list_pending()] == ["gui_type"]


# --- follow-ups on a listed folder ("just move them") ---------------------------------

MOVE_ALL, JUST_MOVE = "انقل المجلدات إلى أسفل سطح المكتب", "انقلها فقط"


def _files_agent(make_agent, *gated):
    """Fake file tools that record (tool, item); item "bad" fails."""
    ex = make_agent()
    listing = {"path": "C:\\Desk", "entries": [{"name": n, "type": "folder"} for n in ("a", "b", "bad")], "count": 3}
    ex.registry.register(_tool("file_list", ex.calls, result=ToolResult(success=True, output=listing)))

    def register(name):
        def handler(params, approved=False):
            if name in gated and not approved:
                return ToolResult(success=False, output=None, requires_permission=True, permission_message="needs PIN")
            item = params.get("target") or params.get("source")
            ex.calls.append((name, item))
            if item == "bad":
                return ToolResult(success=False, output=None, error="not found")
            return ToolResult(success=True, output={"message": f"moved {item}", "source": f"C:\\Desk\\{item}"})
        ex.registry.register(Tool(name=name, description="t", category=ToolCategory.FILE_SYSTEM, parameters=[],
                                  handler=handler, requires_permission=name in gated))
    register("desktop_icon_position")
    register("file_move")
    return ex


def _many(name, key, items):
    return {"content": [_tu(i, name, {key: n})["content"][0] for i, n in enumerate(items)]}


def _last_user_text(ex, call=-1):
    return str(ex._ai_client.make_tool_request.call_args_list[call].args[0]["messages"][-1]["content"])


def test_icon_batch_is_reported_as_a_whole_not_as_its_last_item(make_agent):
    """Telegram log 2026-12-22: 23 icon moves ran (one failed) but the reply named only the last icon."""
    ex = _files_agent(make_agent)
    ex._ai_client.make_tool_request.side_effect = [
        _many("desktop_icon_position", "target", ["bad", "a", "b"]), _text("Moved 2 of 3; bad was not found.")]
    assert ex._process_sync(JUST_MOVE).content == "Moved 2 of 3; bad was not found."
    assert [i for _, i in ex.calls] == ["bad", "a", "b"]
    assert "desktop_icon_position FAILED" in _last_user_text(ex)


def test_follow_up_gets_the_listing_and_the_unfinished_request(make_agent):
    ex = _files_agent(make_agent)
    ex._ai_client.make_tool_request.side_effect = [
        _tu(1, "file_list"), _text("هل أضعها في موضع واحد؟"),
        _text("هل أنت متأكد؟"),
        _tu(2, "desktop_icon_position", {"target": "a"}), _tu(3, "desktop_icon_position", {"target": "b"}), _text("تم نقلها."),
        _text("ok"),
    ]
    ex._process_sync(MOVE_ALL)
    ex._process_sync(JUST_MOVE)
    ex._process_sync("لا ترتبها فقط انقلها")
    asked = _last_user_text(ex, 3)
    assert '["a", "b", "bad"]' in asked and MOVE_ALL in asked and JUST_MOVE in asked
    assert ex.calls == ["file_list", ("desktop_icon_position", "a"), ("desktop_icon_position", "b")]  # one at a time still finishes

    ex._process_sync("hello")
    assert "Unfinished request" not in _last_user_text(ex)  # it was acted on, so it is never replayed


@pytest.mark.parametrize("steps", [
    [_text("Three folders.")],                                                   # answered, nothing left to do
    [_tu(2, "desktop_icon_position", {"target": "a"}), _text("Moved a. More?")],  # acted, then a polite question
])
def test_finished_turn_leaves_no_unfinished_request(make_agent, steps):
    ex = _files_agent(make_agent)
    ex._ai_client.make_tool_request.side_effect = [_tu(1, "file_list"), *steps]
    resp = ex._process_sync("check the folder please")
    assert resp.content == steps[-1]["content"][0]["text"]
    assert ex._working_state.pending_plan == [] and ex._working_state.listing()


def test_approved_move_continues_with_the_rest_of_the_listed_items(make_agent):
    ex = _files_agent(make_agent, "file_move")
    ex._ai_client.make_tool_request.side_effect = [
        _tu(2, "file_move", {"source": "a"}), _tu(3, "file_move", {"source": "b"}), _text("Moved both.")]
    replies = []
    ex.on_resume_complete = lambda res, origin: replies.append(res.content)
    ex._process_sync("what is on my desktop")  # local route, no model call: the listing is kept all the same
    ex._process_sync("move them")  # the first call is alone and nothing in the wording says there are several
    _approve(ex)
    assert '["b", "bad"]' in _last_user_text(ex)  # what was moved is off the list
    _approve(ex)
    assert ex.calls == ["file_list", ("file_move", "a"), ("file_move", "b")] and replies[-1] == "Moved both."


def test_calls_queued_behind_an_approval_are_handed_back(make_agent):
    ex = _files_agent(make_agent, "file_move")
    ex._ai_client.make_tool_request.side_effect = [_many("file_move", "source", ["a", "b", "c"]), _text("ok")]
    ex._process_sync(JUST_MOVE)
    _approve(ex)
    resumed = _last_user_text(ex)
    assert 'file_move {"source": "b"}' in resumed and 'file_move {"source": "c"}' in resumed
    assert ex.calls == [("file_move", "a")]  # handed back to the model, never run past the gate


def test_forget_everything_drops_the_listing(make_agent):
    ex = _files_agent(make_agent)
    ex._ai_client.make_tool_request.side_effect = [_tu(1, "file_list"), _text("Move them where?")]
    ex._process_sync("move the folders")
    assert ex._working_state.pending_plan == ["move the folders"]
    ex.clear_history()
    assert ex._working_state.render() == ""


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
