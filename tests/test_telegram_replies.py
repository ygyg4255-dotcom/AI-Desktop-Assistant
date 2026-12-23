"""Regression: normal Telegram commands and post-PIN tool results must reach Telegram."""
import json
from unittest import mock

import main
from src.agent.approvals import ApprovalManager
from src.agent.tools import ToolResult, create_default_registry
from src.agent.permissions import PermissionGate
from src.services import telegram_service as tg

CHAT = "1111"
TOKEN = "123456789:AAEhBP0av28vWbRYVqzcAbCdEfGhIjKlMnO"


def _updates(*texts):
    return json.dumps({"ok": True, "result": [
        {"update_id": i + 1, "message": {"chat": {"id": int(CHAT)}, "from": {"id": int(CHAT)}, "text": t, "message_id": i}}
        for i, t in enumerate(texts)]}).encode()


def _run_listener(monkeypatch, tmp_path, body, interceptor):
    monkeypatch.setenv("ALTRON_DATA_DIR", str(tmp_path))
    lst = tg.TelegramRemoteListener(TOKEN, CHAT, message_interceptor=interceptor)
    got = []
    lst.remote_command_received.connect(got.append)

    polls = []

    def fake_open(req, timeout=0):
        polls.append(1)
        if len(polls) > 1:  # second poll: stop the loop
            lst.stop()
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = body
        return resp
    monkeypatch.setattr(tg.urllib.request, "urlopen", fake_open)
    lst.run()
    return got


def test_normal_commands_pass_when_interceptor_declines(monkeypatch, tmp_path):
    assert _run_listener(monkeypatch, tmp_path, _updates("Hi"), lambda m: False) == ["Hi"]


def test_pin_reply_is_consumed_not_emitted(monkeypatch, tmp_path):
    assert _run_listener(monkeypatch, tmp_path, _updates("1234"), lambda m: True) == []


def test_broken_interceptor_drops_message_fail_closed(monkeypatch, tmp_path, caplog):
    """The text may be a PIN: a failing interceptor drops it (never emitted or logged) and asks to resend."""
    replies = []
    monkeypatch.setattr(tg, "send_telegram_message_async", lambda text, **kw: replies.append(text))

    def boom(m):
        raise RuntimeError("secret-4821")
    with caplog.at_level("DEBUG"):
        assert _run_listener(monkeypatch, tmp_path, _updates("4821"), boom) == []
    assert "4821" not in caplog.text and "RuntimeError" in caplog.text
    assert replies and "إعادة إرسالها" in replies[0]


def test_post_pin_tool_result_is_sent_to_telegram():
    sent = []
    mgr = ApprovalManager(runner=lambda t, a: ToolResult(success=True, output={"message": "deleted test.py"}),
                          dispatch=lambda fn: fn(), pin_hash=lambda: None)
    mgr.add_listener(main.make_approval_listener([mock.Mock()], notify_telegram=sent.append))
    rid = mgr.create_request("file_delete", {"path": "x"}, channel="telegram", summary="s")
    mgr.resolve(rid, True, "telegram", mgr.get(rid).args_hash)
    assert any("deleted test.py" in s for s in sent)


def test_post_approval_outcome_reaches_the_log(caplog):
    listen = main.make_approval_listener([None])
    with caplog.at_level("INFO"):
        for result in (ToolResult(success=False, output=None, error="disk full"),
                       ToolResult(success=True, output={"content": "PRIVATE-FILE-TEXT"})):
            listen("executed", mock.Mock(tool_name="file_write", channel="hud", meta={}, result=result))
    logged = [r.getMessage() for r in caplog.records if "file_write" in r.getMessage()]
    assert len(logged) == 2 and "disk full" in logged[0]
    assert "PRIVATE-FILE-TEXT" not in caplog.text  # raw tool output may be private: not written to the log file


def test_resumed_reply_is_logged_without_its_text(caplog):
    with caplog.at_level("INFO"):
        main.on_resume_complete(mock.Mock(content="Saved both files."), "hud")
    assert "hud, resumed, 17 characters" in caplog.text and "Saved both" not in caplog.text  # replies may quote private data


def test_resumed_turn_that_asks_again_sends_only_the_card(monkeypatch):
    sent = []
    monkeypatch.setattr(main, "send_telegram_message_async", sent.append)
    main.on_resume_complete(mock.Mock(content="PIN needed: x", error="awaiting approval"), "telegram", object())
    assert sent == []
    main.on_resume_complete(mock.Mock(content="Done.", error=None), "telegram", object())
    assert sent == ["Done."]


def test_file_list_is_safe_and_lists(tmp_path):
    (tmp_path / "a.txt").write_text("x")
    (tmp_path / "sub").mkdir()
    assert "file_list" in PermissionGate.SAFE_TOOLS
    res = create_default_registry().get("file_list").run({"directory": str(tmp_path)})
    assert res.success and {e["name"] for e in res.output["entries"]} == {"a.txt", "sub"}
