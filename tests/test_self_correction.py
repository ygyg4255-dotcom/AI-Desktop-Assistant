"""Bounded self-correction: a failing step may be corrected, never repeated without end, never around a permission gate."""
import copy
import logging
from unittest.mock import MagicMock

import pytest

import src.agent.executor as executor_mod
from src.agent.approvals import ApprovalManager
from src.agent.executor import AgentExecutor
from src.agent.memory import ConversationMemory
from src.agent.tools import Tool, ToolCategory, ToolResult
from src.services.telegram_service import TelegramApprovalBridge

ASK = "please sort out my weekly thing"  # no local command matches it, so the model is asked
OK = ToolResult(True, {"message": "fine"})
LOOK = "capture_and_inspect_screen"


def fail(error, output=None):
    return ToolResult(False, output, error=error)


def use(name, **args):
    return {"type": "tool_use", "id": "t", "name": name, "input": args}


def say(text):
    return [{"type": "text", "text": text}]


@pytest.fixture
def ex(monkeypatch, tmp_path):
    hud = []
    monkeypatch.setattr(executor_mod, "update_hud_status", lambda *a, **k: hud.append(str(k)))
    monkeypatch.setattr(executor_mod.time, "sleep", lambda s: None)
    e = AgentExecutor(ai_client=MagicMock(), database=None, approvals=ApprovalManager(dispatch=lambda fn: fn()),
                      memory=ConversationMemory(memory_file=tmp_path / "memory.json"))
    e.resumed, e.hud = [], hud
    e.on_resume_complete = lambda resp, origin: e.resumed.append(resp)
    return e


def tool(ex, name, *results, asks=False):
    """Register a fake tool; the last result repeats. Returns the inputs of the calls that really ran."""
    ran = []

    def handler(params, approved=False):
        if asks and not approved:
            return ToolResult(False, None, requires_permission=True, permission_message=f"Allow {name}")
        ran.append(params)
        result = results[min(len(ran), len(results)) - 1]
        return result(params) if callable(result) else copy.deepcopy(result)
    ex.registry.register(Tool(name=name, description="t", category=ToolCategory.UTILITY, parameters=[],
                              handler=handler, requires_permission=False))
    return ran


def model(ex, *replies):
    """Script the model; the last reply repeats. Returns what it was told before each reply."""
    told = []

    def request(payload, **_):
        told.append(str(payload["messages"][-1]["content"]))
        return {"content": replies[min(len(told), len(replies)) - 1]}
    ex._ai_client.make_tool_request.side_effect = request
    return told


def approve(ex):
    card = ex.approvals.list_pending()[0]
    assert ex.approvals.resolve(card["id"], True, "hud", card["args_hash"]).outcome == "approved"


# --- hard limits -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("request_text, says", [(ASK, "too many tries failed"), ("رتب لي أمور الأسبوع", "فشلت محاولات كثيرة")])
def test_the_same_failing_tool_is_refused_after_three_replies(ex, request_text, says):
    ran = tool(ex, "file_search", fail("No such folder"))
    told = model(ex, [use("file_search", query="a")])
    resp = ex._process_sync(request_text)
    assert len(ran) == 3 and len(told) == 4
    assert resp.success is False and resp.error == "retry_limit" and says in resp.content and "✅" not in resp.content
    assert "No such folder" not in "".join(ex.hud)  # the HUD feed gets no raw error text


def test_failures_of_different_tools_stop_the_turn_after_five_replies(ex):
    names = ["note_save", "todo_add", "media_control", "file_search", "note_list", "process_list"]
    ran = [tool(ex, n, fail("no luck")) for n in names]
    told = model(ex, *([use(n)] for n in names))
    resp = ex._process_sync(ASK)
    assert [len(r) for r in ran] == [1, 1, 1, 1, 1, 0] and len(told) == 6 and resp.error == "retry_limit"
    assert "did not run the next step (process_list)" in resp.content and "process_list failed" not in resp.content


def test_a_batch_in_one_reply_counts_once(ex):
    ran = tool(ex, "note_save", *[fail("bad title")] * 6, OK)
    told = model(ex, [use("note_save", title=str(i)) for i in range(6)], [use("note_save", title="again")], say("Saved."))
    resp = ex._process_sync(ASK)
    assert len(ran) == 7 and resp.success and "try ONE now" in told[1]


@pytest.mark.parametrize("before", [["note_save"] * 2, ["todo_add", "file_search", "note_list", "process_list"]])
def test_the_reply_that_reaches_a_limit_still_runs_its_whole_batch(ex, before):
    """Item 1 of a batch failing must not leave items 2 and 3 undone."""
    for name in set(before):
        tool(ex, name, fail("no luck"))
    saved = tool(ex, "note_save", fail("bad title"))
    model(ex, *([use(n)] for n in before), [use("note_save", title=t) for t in ("x", "y", "z")], say("None worked."))
    assert ex._process_sync(ASK).success and [r["title"] for r in saved if r] == ["x", "y", "z"]


def test_a_success_gives_the_tool_its_tries_back(ex):
    ran = tool(ex, "note_save", fail("a"), fail("b"), OK, fail("c"), fail("d"), OK)
    model(ex, *[[use("note_save", title=str(i))] for i in range(6)], say("Done."))
    assert ex._process_sync(ASK).success and len(ran) == 6


def test_the_model_can_still_answer_after_the_last_allowed_failure(ex):
    tool(ex, "file_search", fail("No such folder"))
    model(ex, *[[use("file_search", query=str(i))] for i in range(3)], say("I could not find that folder."))
    resp = ex._process_sync(ASK)
    assert resp.success and resp.content == "I could not find that folder."


def test_a_call_written_as_text_has_the_same_limit(ex):
    ran = tool(ex, "file_search", fail("No such folder"))
    model(ex, say('Using tool: file_search with input: {"query": "a"}'))
    assert ex._process_sync(ASK).error == "retry_limit" and len(ran) == 3


def test_the_automatic_look_does_not_replace_the_answer_at_the_limit(ex, monkeypatch):
    """After an on-screen action Ultron looks by itself; at the limit that look must not swallow the model's reply."""
    monkeypatch.setattr(executor_mod, "look", lambda: None)
    monkeypatch.setattr(executor_mod, "screen_changed", lambda before, name: False)
    for name in ("note_save", "todo_add", "file_search", "note_list"):
        tool(ex, name, fail("no luck"))
    tool(ex, "gui_click", OK)
    looks = tool(ex, LOOK, OK)
    model(ex, *([use(n)] for n in ("note_save", "todo_add", "file_search", "note_list", "gui_click")), say("Nothing worked."))
    resp = ex._process_sync(ASK)
    assert resp.success and "Nothing worked." in resp.content and looks == []


def test_an_unknown_tool_counts_too(ex):
    told = model(ex, [use("no_such_tool")])
    assert ex._process_sync(ASK).error == "retry_limit" and len(told) == 4


def test_a_local_command_that_fails_never_calls_the_model(ex, monkeypatch):
    monkeypatch.setattr(executor_mod, "match_local_intent",
                        lambda m: {"tool_name": "media_control", "tool_input": {}, "confirmation": "ok"})
    ran, told = tool(ex, "media_control", fail("no player")), model(ex, say("unused"))
    assert ex._process_sync("next song").success is False and len(ran) == 1 and told == []


# --- approvals keep the counts -------------------------------------------------------------------------------------

def test_counts_survive_approvals_and_the_refused_call_asks_for_nothing(ex):
    ran = tool(ex, "file_delete", fail("in use by another program"), asks=True)
    model(ex, [use("file_delete", path="C:/t/a.txt")])
    ex._process_sync("remove a.txt and then tell me")
    for _ in range(3):
        approve(ex)
    assert len(ran) == 3 and ex.approvals.list_pending() == [] and ex.resumed[-1].error == "retry_limit"


def test_a_turn_in_between_neither_uses_nor_resets_the_counts(ex):
    search = tool(ex, "file_search", fail("No such folder"))
    tool(ex, "file_delete", OK, asks=True)
    model(ex, [use("file_search")], [use("file_search")], [use("file_delete", path="C:/t/none.txt")])
    ex._process_sync(ASK)
    model(ex, [use("file_search")], say("Not found."))
    assert ex._process_sync(ASK).success and len(search) == 3  # a new turn starts at zero
    model(ex, [use("file_search")])
    approve(ex)
    assert len(search) == 4 and ex.resumed[-1].error == "retry_limit"  # 2 before the approval + 1 after it


# --- what the model is invited to do ----------------------------------------------------------------------------------

def test_one_correction_is_invited_then_no_more(ex):
    tool(ex, "file_search", fail("No such folder"))
    told = model(ex, [use("file_search")], [use("file_search")], say("Not found."))
    ex._process_sync(ASK)
    assert "try ONE now" in told[1] and "try ONE now" not in told[2] and "FAILED" in told[2]


@pytest.mark.parametrize("error", [
    "Refusing to type what looks like a secret or API key.",
    "Refused: a Windows password prompt or administrator prompt has the focus.",
    "Camera access is turned OFF in Ultron's Settings, so camera_start cannot run.",
    "Telegram is not configured. Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID first.",
    "GridCraft is not installed: expected C:/x.exe.",
    "Gmail authorization is missing or expired. Re-authorize by running it.",
    "Windows refused this change: Ultron must run as administrator for it.",
    "[WinError 5] Access is denied: 'C:/x'",
    "[Errno 13] Permission denied: 'C:/x'",
    "'lsass' is a protected process and cannot be closed.",
    "Tool 'note_save' is blocked by session settings",
    "Web fetch refused for 'http://10.0.0.1': private address",
])
def test_a_refusal_is_not_an_invitation_to_work_around_it(ex, error):
    tool(ex, "note_save", fail(error))
    told = model(ex, [use("note_save")], say("That is not possible."))
    ex._process_sync(ASK)
    assert "try ONE" not in told[1] and "way around" in told[1]


@pytest.mark.parametrize("error", ["Connection refused", "Could not find any open visible window matching 'refund'"])
def test_an_ordinary_failure_may_still_be_corrected(ex, error):
    tool(ex, "note_save", fail(error))
    told = model(ex, [use("note_save")], say("No."))
    ex._process_sync(ASK)
    assert "try ONE now" in told[1]


# --- an action that may already have happened ------------------------------------------------------------------------

UNCLEAR = ["timed out", "Failed to send message to Telegram", "Telegram rejected or failed to receive 'x.pdf'.",
           "('Connection aborted.', ConnectionResetError(10054))", "Remote end closed connection without response"]


@pytest.mark.parametrize("error", UNCLEAR)
@pytest.mark.parametrize("second", ["hi", "hi again"])
def test_repeating_an_unclear_send_needs_an_approval_card(ex, error, second):
    ran = tool(ex, "send_to_telegram", fail(error), OK)
    told = model(ex, [use("send_to_telegram", message="hi")], [use("send_to_telegram", message=second, _approved=True)],
                 say("Sent."))
    resp = ex._process_sync(ASK)
    assert "try ONE" not in told[1] and "may already have" in told[1]
    assert resp.error == "awaiting approval" and "may already have worked" in resp.content and len(ran) == 1
    assert "may already have worked" in ex.approvals.list_pending()[0]["summary"]
    approve(ex)
    assert [r["message"] for r in ran] == ["hi", second] and ex.resumed[-1].content == "Sent."


def test_the_arabic_question_says_it_may_have_worked(ex):
    tool(ex, "send_to_telegram", fail("timed out"))
    model(ex, [use("send_to_telegram", message="hi")])
    assert "ربما نجحت المحاولة السابقة" in ex._process_sync("رتب لي أمور الأسبوع").content


def test_the_question_names_the_file(ex):
    tool(ex, "telegram_send_file", fail("timed out"))
    model(ex, [use("telegram_send_file", path="C:/Users/me/vault.kdbx")])
    ex._process_sync(ASK)
    assert "vault.kdbx" in ex.approvals.list_pending()[0]["summary"]


def test_a_tool_that_always_asks_keeps_its_own_question(ex):
    """Its card names the recipient; the generic "again" question would hide that. The chat text adds the warning."""
    ran = tool(ex, "whatsapp_send", fail("timed out"), asks=True)
    model(ex, [use("whatsapp_send", recipient="Sara", message="b")])
    ex._process_sync(ASK + " and then tell me")
    approve(ex)
    assert len(ran) == 1 and "may already have worked" in ex.resumed[-1].content
    assert ex.approvals.list_pending()[0]["summary"] == "Allow whatsapp_send"


class FakeTelegram:
    def __init__(self):
        self.cards = []

    def call(self, method, payload):
        self.cards.append(payload["text"])
        return {"result": {"message_id": 1}}


@pytest.mark.parametrize("pin", [False, True])
@pytest.mark.parametrize("name, args, names", [
    ("gmail_send_email", {"to": "sara@example.com", "subject": "s", "body": "b"}, "sara@example.com"),
    ("gmail_send_email", {"to": "x" * 400, "subject": "s", "body": "b"}, "xxx"),  # a long card is cut at its end, not here
    ("whatsapp_send", {"recipient": "Sara", "message": "b"}, "Allow whatsapp_send"),
    ("terminal_execute", {"command": "mytool --publish"}, "أمر غير مصنّف"),  # its card never shows the generic question
])
def test_the_telegram_card_of_a_repeat_says_it_may_have_worked(ex, name, args, names, pin):
    api = FakeTelegram()
    bridge = TelegramApprovalBridge(ex.approvals, api, "7", dispatch=lambda fn: fn())
    ex.approvals.add_listener(lambda event, req: bridge.send_request(req) if event == "created" else None)
    tool(ex, name, fail("timed out"), asks=True)
    model(ex, [use(name, **args)])
    ex._process_sync(ASK + " and then tell me")
    approve(ex)
    if pin:  # the second card is then a PIN prompt
        ex.approvals.cancel(ex.approvals.list_pending()[0]["id"], "hud")
        ex.approvals._pin_hash = lambda: "a hash"
        ex._request_approval(name, args, ToolResult(False, None, requires_permission=True, permission_message=f"Allow {name}"))
    first, again = api.cards[0], api.cards[-1]
    assert "ربما نجحت المحاولة السابقة" in again and names in again and ("الرمز السري" in again) is pin
    assert "ربما نجحت المحاولة السابقة" not in first and names in first


def test_a_repeat_the_owner_approved_clears_the_doubt(ex):
    ran = tool(ex, "send_to_telegram", fail("timed out"), OK)
    model(ex, *[[use("send_to_telegram", message=m)] for m in ("a", "a", "b")], say("Sent."))
    ex._process_sync(ASK)
    approve(ex)
    assert len(ran) == 3 and ex.approvals.list_pending() == []


@pytest.mark.parametrize("name, args", [
    ("web_search", {"query": "x"}), ("app_close", {"app_name": "x"}), ("network_control", {"action": "wifi_status"}), (LOOK, {}),
    ("terminal_execute", {"command": "Get-Date"})])
def test_reads_and_closing_apps_repeat_without_a_card(ex, name, args):
    ran = tool(ex, name, fail("it timed out"))
    told = model(ex, [use(name, **args)], [use(name, **args)], say("No answer."))
    assert ex._process_sync(ASK).success and len(ran) >= 2 and "try ONE now" in told[1]


def test_a_read_only_command_does_not_clear_the_doubt(ex):
    ran = tool(ex, "terminal_execute", fail("Command execution timed out"), OK)
    model(ex, *[[use("terminal_execute", command=c)] for c in ("mytool --publish", "Get-Date", "mytool --publish")])
    ex._process_sync(ASK)
    approve(ex)  # Get-Date: any command asks once a command's output was read in the turn
    assert len(ran) == 2 and "may already have worked" in ex.resumed[-1].content


def test_after_untrusted_content_the_card_still_names_that_reason(ex):
    """The repeat check comes after the untrusted-content gate, so it never replaces that warning."""
    ran = tool(ex, "send_to_telegram", fail("timed out"))
    tool(ex, "gmail_read_message", OK)
    model(ex, [use("send_to_telegram", message="a")], [use("gmail_read_message", message_id="1")],
          [use("send_to_telegram", message="a")])
    ex._process_sync(ASK)
    card = ex.approvals.list_pending()[0]
    assert len(ran) == 1 and "untrusted content" in card["summary"] and card["tainted"]


# --- cancel -----------------------------------------------------------------------------------------------------------

def test_cancel_stops_the_calls_still_queued(ex):
    ran = tool(ex, "note_save", lambda p: (ex.cancel(), OK)[1])
    model(ex, [use("note_save", title=str(i)) for i in range(3)])
    resp = ex._process_sync(ASK)
    assert len(ran) == 1 and resp.error == "cancelled" and "note_save ok" in resp.content


def test_cancel_stops_queued_parallel_reads(ex):
    ran = tool(ex, "note_read", lambda p: (ex.cancel(), OK)[1])
    model(ex, [use("note_read", title=str(i)) for i in range(40)])
    assert ex._process_sync(ASK).error == "cancelled" and len(ran) <= 4  # at most the ones already running


def test_cancel_stops_the_automatic_retry(ex):
    ran = tool(ex, "web_fetch", lambda p: (ex.cancel(), fail("timed out"))[1])
    model(ex, [use("web_fetch", url="http://a.example")])
    ex._process_sync(ASK)
    assert len(ran) == 1


# --- crashes, private text and the reason the model gets ----------------------------------------------------------------

def crash(params):
    raise OSError("cannot open 'Divorce letter.docx': my private mail")


def test_a_crash_in_the_automatic_retry_fails_the_step_not_the_turn(ex):
    ran = tool(ex, "file_read", fail("the file is busy"), crash)
    model(ex, [use("file_read", path="x")], say("I could not read it."))
    resp = ex._process_sync(ASK)
    assert len(ran) == 2 and resp.success and resp.content == "I could not read it."


@pytest.mark.parametrize("results, logged", [
    ((crash,), ["file_read", "OSError", "test_self_correction.py:"]),
    ((fail("'Divorce letter.docx' is busy, my private mail"), OK), ["Retrying", "file_read"]),
])
def test_the_log_gets_no_error_text(ex, caplog, results, logged):
    tool(ex, "file_read", *results)
    model(ex, [use("file_read", path="x")], say("ok"))
    with caplog.at_level(logging.DEBUG):
        ex._process_sync(ASK)
    assert "Divorce" not in caplog.text and "private mail" not in caplog.text
    assert any(all(part in r.getMessage() for part in logged) for r in caplog.records)


def test_a_failed_command_tells_the_exit_code_and_its_output(ex):
    tool(ex, "terminal_execute", fail("", {"stdout": "3 tests failed", "stderr": "", "exit_code": 7}))
    told = model(ex, [use("terminal_execute", command="mytool --check")], say("3 tests failed."))
    ex._process_sync(ASK)
    assert "exit code 7" in told[1] and "3 tests failed" in told[1]


def test_a_long_error_is_shortened_and_keeps_both_ends(ex):
    tool(ex, "note_save", fail("START " + "x" * 50_000 + " END"))
    told = model(ex, [use("note_save")], say("No."))
    ex._process_sync(ASK)
    assert "START" in told[1] and "END" in told[1] and len(told[1]) < 3000


def test_a_secret_on_the_cut_is_removed_whole(ex):
    secret = "sk-ant-" + "A1b2C3d4" * 6
    for lead in range(700, 760, 5):  # wherever the cut falls
        tool(ex, "note_save", fail("y " * (lead // 2) + secret + " z" * 5000))
        told = model(ex, [use("note_save")], say("No."))
        ex._process_sync(ASK)
        assert "A1b2" not in told[1] and "C3d4" not in told[1]
