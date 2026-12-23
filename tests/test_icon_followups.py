"""Icon moves: clean targets, read-back verification, honest replies and follow-ups (Telegram log 2026-12-22)."""
import json
from unittest.mock import MagicMock

import pytest

import src.agent.executor as executor_mod
import src.services.desktop_icon_service as icons_mod
from src.agent import tools
from src.agent.approvals import ApprovalManager
from src.agent.executor import AgentExecutor
from src.agent.local_router import match_local_intent, parse_move_command
from src.agent.memory import ConversationMemory
from src.agent.tools import Tool, ToolCategory, ToolResult
from src.agent.working_state import WorkingState

CELL = (95, 130)


# --- 1. target extraction -------------------------------------------------------------

@pytest.mark.parametrize("text,target,position", [
    ("حرك extension chrome الى اسفل سطح المكتب", "extension chrome", "bottom"),  # the live failure
    ("انقل مجلد her إلى أعلى يمين سطح المكتب", "her", "top_right"),
    ("ضع أيقونة تقرير Ultron التقني الشامل في الوسط", "تقرير Ultron التقني الشامل", "center"),
    ("حرك SiteWib على سطح المكتب إلى الأسفل", "SiteWib", "bottom"),
    ("انقل ملف her لليسار", "her", "left"),
    ("move extension chrome to the bottom of the desktop", "extension chrome", "bottom"),
    ("move the file report.pdf to the top left", "report.pdf", "top_left"),
    ("Move New folder to the right side of my desktop", "New folder", "right"),
])
def test_icon_command_gives_a_clean_target(text, target, position):
    intent = match_local_intent(text)
    assert intent["tool_name"] == "desktop_icon_position"
    assert intent["tool_input"] == {"target": target, "position": position}


@pytest.mark.parametrize("text,query,position", [
    ("ضع نافذة المتصفح المفتوح على موقع omniroute في يمين الشاشة", "نافذة المتصفح المفتوح على موقع omniroute", "right"),
    ("حرك كروم الى اليسار", "كروم", "left"),
    ("كبر نافذة كروم", "نافذة كروم", "maximize"),
    ("move chrome to the right", "chrome", "right"),
    ("snap brave left", "brave", "left"),
    ("maximize the chrome window", "chrome window", "maximize"),
    ("move the browser window to the left of the desktop", "browser window", "left"),
])
def test_window_command_still_moves_the_window(text, query, position):
    intent = match_local_intent(text)
    assert intent["tool_name"] == "move_application_window"
    assert intent["tool_input"] == {"window_query": query, "position": position}


@pytest.mark.parametrize("text", [
    "انقلها", "امسحه", "انقل المجلدات إلى أسفل سطح المكتب", "حرك هذا الى اسفل سطح المكتب",  # needs the context
    "move it to the bottom of the desktop", "move all files to the top of the desktop",
    "انقل تقرير من التنزيلات إلى أسفل سطح المكتب",        # a file move, not a placement
    "هل ترى المتصفح على اليسار", "اريد ان تنقل كروم الى اليمين لو سمحت",  # used to run with the sentence as the title
    "move chrome to the left of the desktop",              # window or shortcut? the model decides
    "set the volume to the middle",
])
def test_anything_else_is_left_to_the_model(text):
    assert (match_local_intent(text) or {}).get("tool_name") not in ("desktop_icon_position", "move_application_window")


def test_leaked_window_code_never_uses_the_sentence_as_a_title_or_claims_success():
    ex = MagicMock()
    ex._execute_tool.return_value = ToolResult(success=False, output=None, error="no such window")
    leak = "import win32gui\nwin32gui.MoveWindow(h, 0, 0, 1, 1, True)"
    text, _ = executor_mod.intercept_raw_code_or_payload(leak, "حرك كروم الى اليسار", ex)
    assert ex._execute_tool.call_args.args[1] == {"window_query": "كروم", "position": "left"}
    assert "بنجاح" not in text and "no such window" in text
    ex._execute_tool.reset_mock()
    text, _ = executor_mod.intercept_raw_code_or_payload(leak, "رتب لي النوافذ من فضلك", ex)
    assert not ex._execute_tool.called and "بنجاح" not in text


# --- 2. the desktop itself --------------------------------------------------------------

@pytest.fixture
def desk(monkeypatch):
    """A fake icon grid; names in ``stuck`` ignore the move, ``blind`` breaks the read-back."""
    d = MagicMock(stuck=set(), blind=False)
    d.icons = [{"index": i, "name": n, "x": 14 + 95 * i, "y": 2} for i, n in enumerate(("her", "Google Chrome", "extension chrome"))]

    def read():
        return [] if d.blind and d.moves else [dict(ic) for ic in d.icons]

    def move(_hwnd, index, x, y):
        d.moves.append((d.icons[index]["name"], x, y))
        if d.icons[index]["name"] not in d.stuck:
            d.icons[index].update(x=x, y=y)
    d.moves = []
    monkeypatch.setattr(icons_mod.platform, "system", lambda: "Windows")
    monkeypatch.setattr(icons_mod, "get_desktop_listview_hwnd", lambda: 1)
    monkeypatch.setattr(icons_mod, "get_desktop_icons", read)
    monkeypatch.setattr(icons_mod, "get_screen_dimensions", lambda: (1920, 1080))
    monkeypatch.setattr(icons_mod, "_grid_cell", lambda hwnd: CELL)
    monkeypatch.setattr(icons_mod, "_auto_arrange_on", lambda hwnd: False)
    monkeypatch.setattr(icons_mod, "_set_icon_position", move)
    monkeypatch.setattr(icons_mod, "_repaint", lambda hwnd: None)
    return d


def _move(**params):
    return tools.desktop.handle_desktop_icon_position(params)


def test_icon_named_after_a_browser_is_moved_as_an_icon(desk, monkeypatch):
    monkeypatch.setattr(tools.desktop, "handle_move_application_window", lambda p: pytest.fail("treated as a window"))
    res = _move(target="extension chrome", position="bottom")
    assert res.success and res.output["results"][0]["status"] == "moved" and desk.icons[2]["y"] > 800


def test_whole_sentence_as_target_is_reduced_to_the_name(desk):
    assert _move(target="حرك extension chrome الى اسفل سطح المكتب").output["items"] == ["extension chrome"]
    assert desk.icons[2]["y"] > 800


def test_window_words_still_go_to_the_window_mover(desk, monkeypatch):
    seen = []
    monkeypatch.setattr(tools.desktop, "handle_move_application_window", lambda p: seen.append(p) or ToolResult(True, {}))
    _move(target="نافذة المتصفح", position="left")
    assert seen == [{"window_query": "نافذة المتصفح", "position": "left"}] and not desk.moves


@pytest.mark.parametrize("target", ["Google Chrome.lnk", "C:\\Users\\me\\Desktop\\Google Chrome.lnk", "google chrome shortcut"])
def test_shortcut_names_match_the_label_on_the_desktop(desk, target):
    assert _move(target=target, position="bottom").output["items"] == ["Google Chrome"]


def test_icon_that_did_not_move_is_a_failure_with_the_reason(desk, monkeypatch):
    desk.stuck = {"her"}
    monkeypatch.setattr(icons_mod, "_auto_arrange_on", lambda hwnd: True)
    res = _move(target="her", position="bottom")
    assert not res.success and "'her'" in res.error and "(14, 2)" in res.error and "Auto arrange" in res.error


def test_batch_reports_each_icon(desk):
    desk.stuck = {"her"}
    res = _move(target="all", position="bottom")
    assert not res.success and "Moved 2 of 3" in res.error and "'her'" in res.error
    assert {r["name"]: r["status"] for r in res.output["results"]} == {
        "her": "failed", "Google Chrome": "moved", "extension chrome": "moved"}


def test_unreadable_desktop_is_unverified_not_success(desk):
    desk.blind = True
    res = _move(target="her", position="bottom")
    assert res.output["results"][0]["status"] == "unverified" and "Moved" not in res.output["message"]


def test_icons_sent_to_one_place_do_not_stack(desk):
    for name in ("her", "Google Chrome", "extension chrome"):
        assert _move(target=name, position="bottom").output["results"][0]["status"] == "moved"
    assert len({(ic["x"], ic["y"]) for ic in desk.icons}) == 3


def test_overlap_at_explicit_coordinates_is_reported(desk):
    row = _move(target="her", x=109, y=2).output["results"][0]
    assert row["status"] == "unverified" and "Google Chrome" in row["detail"]


# --- 3. working state ---------------------------------------------------------------------

def _ok(tool, inp, out=None):
    return tool, inp, ToolResult(success=True, output=out or {})


def _fail(tool, inp, err="not found"):
    return tool, inp, ToolResult(success=False, output=None, error=err)


def _state(*turns):
    ws = WorkingState()
    for turn in turns:
        ws.begin_turn()
        for call in turn:
            ws.record(*call)
    return ws


def _subject(ws):
    return [i["name"] for i in ws.subject()]


def test_failed_item_is_the_subject_until_it_succeeds():
    batch = [_ok("desktop_icon_position", {"target": "a"}), _fail("desktop_icon_position", {"target": "extension chrome"}),
             _ok("desktop_icon_position", {"target": "b"})]
    ws = _state(batch, [])  # an unrelated turn in between changes nothing
    assert _subject(ws) == ["extension chrome"]
    text = ws.render()
    assert 'moved ["a", "b"]' in text and 'failed ["extension chrome"]' in text and "not found" in text
    ws.begin_turn()
    ws.record(*_ok("desktop_icon_position", {"target": "Extension Chrome"}))
    assert _subject(ws) == ["Extension Chrome"] and "failed" not in ws.render()


def test_newer_work_replaces_an_old_failure_as_the_subject():
    ws = _state([_fail("desktop_icon_position", {"target": "x"})], [_ok("file_write", {"path": "~/Desktop/notes.txt"})])
    assert _subject(ws) == ["notes.txt"]
    assert 'failed ["x"]' in ws.render()  # still known, just not what "it" means


def test_window_mover_failure_is_remembered_and_a_later_icon_move_clears_it():
    ws = _state([_fail("move_application_window", {"window_query": "extension chrome", "position": "bottom"})])
    assert _subject(ws) == ["extension chrome"]
    ws.record(*_ok("desktop_icon_position", {"target": "extension chrome"}))
    assert "failed" not in ws.render()


def test_recheck_corrects_an_earlier_success(desk):
    ws = _state([_ok("desktop_icon_position", {"target": n}, _move(target=n, position="bottom").output) for n in ("her", "extension chrome")])
    assert "confirmed" in ws.recheck_icons() and _subject(ws) == ["her", "extension chrome"]
    desk.icons[2].update(x=1819, y=2)  # Explorer put it back
    ws.begin_turn()
    note = ws.recheck_icons()
    assert "extension chrome" in note and "(1819, 2)" in note and _subject(ws) == ["extension chrome"]


def test_item_status_expires(monkeypatch):
    from src.agent import working_state
    now = [0.0]
    monkeypatch.setattr(working_state.time, "monotonic", lambda: now[0])
    ws = _state([_fail("desktop_icon_position", {"target": "x"})])
    now[0] = working_state._LISTING_TTL + 1
    assert ws.render() == ""


# --- 4. whole turns --------------------------------------------------------------------------

def _tu(name, **args):
    return {"type": "tool_use", "id": "t", "name": name, "input": args}


def _calls(*blocks):
    return {"content": list(blocks)}


def _text(t):
    return {"content": [{"type": "text", "text": t}]}


@pytest.fixture
def agent(monkeypatch, tmp_path):
    monkeypatch.setattr(executor_mod, "update_hud_status", lambda *a, **k: None)
    ex = AgentExecutor(ai_client=MagicMock(), database=None, approvals=ApprovalManager(dispatch=lambda fn: fn()),
                       memory=ConversationMemory(memory_file=tmp_path / "memory.json"))
    ex.ran, ex.broken = [], {"extension chrome"}

    def register(name, key, gated=False):
        def handler(params, approved=False):
            if gated and not approved:
                return ToolResult(success=False, output=None, requires_permission=True, permission_message="needs PIN")
            item = params.get(key) if key else name
            ex.ran.append((name, item))
            if item in ex.broken:
                return ToolResult(success=False, output=None, error="icon not found")
            # a real screenshot carries an image, so the turn goes on to the model
            image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": ""}} if not key else None
            return ToolResult(success=True, output={"message": f"{name} done"}, image=image)
        ex.registry.register(Tool(name=name, description="t", category=ToolCategory.UTILITY, parameters=[],
                                  handler=handler, requires_permission=gated))
    register("desktop_icon_position", "target")
    register("capture_and_inspect_screen", "")
    register("file_move", "source", gated=True)
    return ex


def _say(ex, message, *replies):
    ex._ai_client.make_tool_request.side_effect = list(replies)
    return ex._process_sync(message).content


def _sent(ex, call=-1):
    return json.dumps(ex._ai_client.make_tool_request.call_args_list[call].args[0]["messages"], ensure_ascii=False)


def _batch(ex, reply="نُقل a و b، ولم أجد extension chrome."):
    names = ("a", "extension chrome", "b")
    return _say(ex, "انقل المجلدات إلى أسفل سطح المكتب", _calls(*(_tu("desktop_icon_position", target=n) for n in names)), _text(reply))


def test_follow_up_retries_only_the_failed_item(agent):
    _batch(agent)
    _say(agent, "هل تستطيع رؤيته على سطح المكتب", _calls(_tu("capture_and_inspect_screen")), _text("نعم، في الركن الأعلى."))
    agent.broken.clear()
    agent.ran.clear()
    _say(agent, "انقلها", _calls(_tu("desktop_icon_position", target="extension chrome")), _text("نقلته."))
    asked = _sent(agent, -2)
    assert 'failed [\\"extension chrome\\"]' in asked and "only" in asked
    assert agent.ran == [("desktop_icon_position", "extension chrome")]
    assert [i["status"] for i in agent._working_state.subject()] == ["moved"]


@pytest.mark.parametrize("claim", ["✅ تم نقل جميع المجلدات بنجاح.", "✅ تم نقل a و extension chrome و b."])
def test_false_success_is_corrected_from_the_receipts(agent, claim):
    reply = _batch(agent, claim)
    assert reply.startswith(claim) and "❌" in reply and "extension chrome" in reply and "icon not found" in reply


def test_honest_reply_is_left_alone(agent):
    assert _batch(agent) == "نُقل a و b، ولم أجد extension chrome."


def test_silent_model_reports_every_item_not_the_last_one(agent):
    reply = _batch(agent, "")
    assert "(2): a, b" in reply and "extension chrome" in reply


@pytest.mark.parametrize("question", ["هل أنت متأكد", "هل انت متأكد؟", "ماذا تقول", "are you sure?", "did it work?"])
def test_questions_about_earlier_work_change_nothing(agent, question):
    _batch(agent)
    agent.ran.clear()
    _say(agent, question, _calls(_tu("capture_and_inspect_screen")), _calls(_tu("desktop_icon_position", target="a")),
         _calls(_tu("file_move", source="a")), _text("لم يُنقل extension chrome."))
    assert agent.ran == [("capture_and_inspect_screen", "capture_and_inspect_screen")]
    assert agent.approvals.list_pending() == []  # and it does not ask for a PIN either
    assert [i["name"] for i in agent._working_state.subject()] == ["extension chrome"]


def test_a_sure_question_cannot_be_answered_with_a_false_yes(agent):
    _batch(agent)
    assert "extension chrome" in _say(agent, "هل أنت متأكد", _text("نعم، كل شيء في مكانه."))


@pytest.mark.parametrize("request_text", ["هل أنت متأكد؟ انقلها مرة أخرى", "are you sure? move it again", "هل تمانع نقل المجلد"])
def test_an_explicit_re_run_is_not_treated_as_a_question(agent, request_text):
    _say(agent, request_text, _calls(_tu("desktop_icon_position", target="a")), _text("Done."))
    assert agent.ran == [("desktop_icon_position", "a")]


def test_short_answers_keep_the_request_after_a_screenshot(agent):
    """The reply to a screenshot is never stored, so "نعم" used to arrive with nothing to say yes to."""
    look = _calls(_tu("capture_and_inspect_screen"))
    wish = "ضعها بشكل افقى في الصفوف الثلاتة"
    _say(agent, wish, look, _text("هل أبدأ الآن؟ 🙂"))
    _say(agent, "هل أنت متأكد", _text("نعم. هل أبدأ؟"))  # a question in between does not lose it
    _say(agent, "الملفات فقط", look, _text("هل أبدأ؟"))
    _say(agent, "نعم", _calls(_tu("desktop_icon_position", target="a")), _text("نُقل a."))
    asked = _sent(agent, -2)
    assert "Unfinished request" in asked and wish in asked.split("Unfinished request")[1]
    assert "الملفات فقط" in asked.split("Unfinished request")[1] and "هل أنت متأكد" not in asked.split("Unfinished request")[1]
    assert agent._working_state.pending_plan == []


def test_screenshot_syncs_status_silently(agent, desk):
    """An icon the user dragged away later is known to the model, but an unrelated answer is not decorated with it."""
    agent.registry.register(Tool(name="desktop_icon_position", description="t", category=ToolCategory.UTILITY, parameters=[],
                                 handler=tools.desktop.handle_desktop_icon_position, requires_permission=False))
    _say(agent, "حرك her الى اسفل سطح المكتب")
    desk.icons[0].update(x=1819, y=2)
    assert _say(agent, "ماذا على الشاشة", _calls(_tu("capture_and_inspect_screen")), _text("سطح المكتب.")) == "سطح المكتب."
    assert "0 of 1 moved icons confirmed" in _sent(agent)
    assert [(i["name"], i["status"]) for i in agent._working_state.subject()] == [("her", "failed")]


def test_plain_chat_question_is_not_a_pending_request(agent):
    _say(agent, "tell me a joke", _text("Knock knock. Want another?"))
    assert agent._working_state.pending_plan == []


def test_items_waiting_for_a_pin_are_pending_and_each_asks(agent):
    moves = _calls(_tu("file_move", source="a"), _tu("file_move", source="b"))
    _say(agent, "انقلها إلى المستندات", moves)
    assert [(i["name"], i["status"]) for i in agent._working_state.subject()] == [("a", "pending"), ("b", "pending")]
    agent._ai_client.make_tool_request.side_effect = [_calls(_tu("file_move", source="b")), _text("نُقل a و b.")]
    for name in ("a", "b"):
        (req,) = agent.approvals.list_pending()
        assert agent.approvals.get(req["id"]).args["source"] == name
        agent.approvals.resolve(req["id"], True, "hud", req["args_hash"])
    assert agent.ran == [("file_move", "a"), ("file_move", "b")]
    assert [i["status"] for i in agent._working_state.subject()] == ["moved", "moved"]


def test_direct_icon_command_answers_from_the_receipt_in_the_users_language(agent):
    ok = _say(agent, "حرك her الى اسفل سطح المكتب")
    bad = _say(agent, "حرك extension chrome الى اسفل سطح المكتب")
    assert "her" in ok and "✅" in ok and "done" not in ok
    assert "❌" in bad and "extension chrome" in bad and "Action failed" not in bad
    assert not agent._ai_client.make_tool_request.called


def test_parser_ignores_plain_names():
    assert parse_move_command("extension chrome") is None and parse_move_command("") is None
