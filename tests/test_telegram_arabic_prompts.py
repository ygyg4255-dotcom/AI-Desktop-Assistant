"""Telegram approval/PIN messages: plain Arabic, no emojis, no raw tool names or JSON."""
import re
from types import SimpleNamespace as NS
from unittest import mock

import main
from src.agent.approvals import ApprovalManager
from src.agent.executor import AgentExecutor
from src.agent.tools import ToolResult
from src.services.telegram_service import TelegramApprovalBridge

EMOJI = re.compile("[←-⇿⌀-⏿☀-➿⬀-⯿️\U0001F000-\U0001FAFF]")
CHAT = OWNER = "7"
PIN = "4821"


class FakeApi:
    def __init__(self):
        self.calls = []

    def call(self, method, payload):
        self.calls.append((method, payload))
        return {"result": {"message_id": 42}}

    def texts(self):
        return [p.get("text", "") for _, p in self.calls]


def _setup(pin=True, ttl=120):
    from src.security.pin import hash_pin
    h = hash_pin(PIN) if pin else ""
    mgr = ApprovalManager(runner=lambda t, a: ToolResult(success=True, output={"message": "ok"}),
                          ttl=ttl, dispatch=lambda fn: fn(), pin_hash=lambda: h)
    api = FakeApi()
    bridge = TelegramApprovalBridge(mgr, api, CHAT, OWNER, dispatch=lambda fn: fn())
    rid = mgr.create_request("file_delete", {"path": "~/Desktop/test.py"}, "telegram", summary="Move x")
    return mgr, api, bridge, rid


def _msg(text):
    return {"chat": {"id": int(CHAT)}, "from": {"id": int(OWNER)}, "text": text, "message_id": 5}


def _clean(text):
    assert not EMOJI.search(text), text
    assert "file_delete" not in text and "{" not in text, text


def test_pin_prompt_exact_format_and_clean():
    _, api, bridge, rid = _setup()
    bridge.send_request(bridge._manager.get(rid))
    text = api.texts()[0]
    assert text == "الرمز السري مطلوب: نقل test.py من Desktop إلى سلة المحذوفات"
    _clean(text)


def test_pin_prompt_is_one_line_and_names_a_risk_hidden_in_the_tail():
    mgr, api, bridge, _ = _setup()
    cmd = "echo " + "x" * 400 + "\nRemove-Item C:/important"
    rid = mgr.create_request("terminal_execute", {"command": cmd, "summary": "List files"}, "telegram")
    bridge.send_request(mgr.get(rid))
    text = api.texts()[0]
    assert "\n" not in text and "حذف ملفات" in text and "important (C:)" in text  # the risky tail is never dropped
    assert "Remove-Item" not in text and "echo" not in text and "more chars" not in text
    assert "List files" not in text  # the model's own unverified summary


def test_pin_accept_wrong_cancel_messages_clean():
    mgr, api, bridge, rid = _setup()
    bridge.send_request(mgr.get(rid))
    bridge.handle_message(_msg("0000"))
    bridge.handle_message(_msg(PIN))
    assert "تم قبول الرمز السري — جارٍ التنفيذ..." in api.texts()
    rid2 = mgr.create_request("file_delete", {"path": "a"}, "telegram", summary="s")
    bridge.send_request(mgr.get(rid2))
    bridge.handle_message(_msg("إلغاء"))
    for t in api.texts():
        _clean(t)


def test_timeout_and_button_messages_clean():
    mgr, api, bridge, rid = _setup(pin=False)
    bridge.send_request(mgr.get(rid))
    req = mgr.get(rid)
    req.status = "expired"
    bridge.on_resolved(req)
    texts = api.texts()
    assert any("انتهت المهلة" in t for t in texts)
    buttons = [b["text"] for b in api.calls[0][1]["reply_markup"]["inline_keyboard"][0]]
    assert buttons == ["موافقة", "رفض"]
    for t in texts + buttons:
        _clean(t)


def test_callback_replies_clean():
    mgr, api, bridge, rid = _setup(pin=False)
    bridge.handle_callback_query({"id": "1", "data": "ap:a:x:y", "message": {"chat": {"id": 1}}, "from": {"id": 1}})
    bridge.handle_callback_query({"id": "2", "data": "bad", "message": {"chat": {"id": int(CHAT)}}, "from": {"id": int(OWNER)}})
    for t in api.texts():
        _clean(t)


def test_executor_pin_wait_message_matches_format():
    text = AgentExecutor.approval_wait_message("telegram", "file_delete", "Move x", True, pin=True,
                                               args={"path": "~/Desktop/a.txt"})
    assert text == "الرمز السري مطلوب: نقل a.txt من Desktop إلى سلة المحذوفات"
    _clean(text)
    assert AgentExecutor.approval_wait_message("telegram", "file_delete", "Move x", pin=True) == "PIN needed: Move x"
    for origin, pin, ar in [("hud", False, True), ("voice", False, False), ("telegram", False, True)]:
        _clean(AgentExecutor.approval_wait_message(origin, "file_delete", "Move x", ar, pin=pin))


def test_post_approval_result_messages_clean():
    sent = []
    listener = main.make_approval_listener([mock.Mock()], notify_telegram=sent.append)
    ok = NS(tool_name="file_delete", channel="telegram", meta={},
            result=NS(success=True, output={"message": "تم حذف test.py"}))
    bad = NS(tool_name="file_delete", channel="telegram", meta={}, result=NS(success=False, error="boom", output=None))
    listener("executed", ok)
    listener("executed", bad)
    assert len(sent) == 2
    for t in sent:
        _clean(t)
