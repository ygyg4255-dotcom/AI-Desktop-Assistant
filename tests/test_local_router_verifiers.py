"""Local router routes (EN/AR), post-run verifiers, failure counter, PySide6-free services."""
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import src.agent.executor as executor_mod
import src.agent.verifiers as verifiers
from src.agent.executor import AgentExecutor
from src.agent.local_router import match_local_intent
from src.agent.memory import ConversationMemory
from src.agent.tool_prompts import tool_result_prompt
from src.agent.tools import Tool, ToolCategory, ToolResult
from src.agent.verifiers import VERIFIERS, verify_result


@pytest.mark.parametrize("text,tool,args", [
    ("open notepad", "app_open", {"app_name": "notepad"}),
    ("افتح كروم", "app_open", {"app_name": "chrome"}),
    ("close notepad", "app_close", {"app_name": "notepad"}),
    ("اغلق كروم", "app_close", {"app_name": "chrome"}),
    ("find file report in documents", "file_search", {"query": "report", "directory": "~/Documents"}),
    ("ابحث عن ملف تقرير", "file_search", {"query": "تقرير"}),
    ("show my desktop", "file_list", {"directory": "desktop"}),
    ("ماذا في سطح المكتب", "file_list", {"directory": "desktop"}),
    ("pause", "media_control", {"action": "play_pause"}),
    ("next song", "media_control", {"action": "next"}),
    ("التالي", "media_control", {"action": "next"}),
    ("system info", "system_info", {}),
    ("lock my pc", "power_control", {"action": "lock"}),
    ("اقفل الجهاز", "power_control", {"action": "lock"}),
    ("sleep", "power_control", {"action": "sleep"}),
    ("my todos", "todo_list", {}),
    ("ما هي مهامي", "todo_list", {}),
    ("notes", "note_list", {}),
    ("reminders", "list_reminders", {}),
    ("read note shopping", "note_read", {"title_or_id": "shopping"}),
])
def test_table_routes(text, tool, args):
    intent = match_local_intent(text)
    assert intent and intent["tool_name"] == tool and intent["tool_input"] == args


@pytest.mark.parametrize("text", ["what time is it", "كم الساعة؟", "what's the date", "تاريخ اليوم"])
def test_time_and_date_need_no_tool(text):
    intent = match_local_intent(text)
    assert intent["tool_name"] is None and intent["confirmation"]


@pytest.mark.parametrize("text", ["shutdown", "restart", "open the door", "search for cats", "open youtube"])
def test_unrouted_goes_to_llm(text):
    assert match_local_intent(text) is None


@pytest.mark.parametrize("text", ["Close yourself after 1 minute", "remind me in 5 minutes"])
def test_minute_does_not_trigger_mute(text):
    intent = match_local_intent(text)
    assert not intent or intent.get("tool_input") != {"action": "volume_mute"}


@pytest.mark.parametrize("text", ["mute", "mute volume", "unmute"])
def test_mute_still_routes(text):
    assert match_local_intent(text)["tool_input"] == {"action": "volume_mute"}


def _executor(tmp_path, monkeypatch):
    monkeypatch.setattr(executor_mod, "update_hud_status", lambda *a, **k: None)
    return AgentExecutor(ai_client=MagicMock(), database=None,
                         memory=ConversationMemory(memory_file=tmp_path / "memory.json"))


def test_local_time_makes_no_api_call(tmp_path, monkeypatch):
    ex = _executor(tmp_path, monkeypatch)
    resp = ex._process_sync("what time is it")
    assert resp.success and resp.content and not ex._ai_client.make_tool_request.called
    assert resp.tools_used == []


def test_local_file_list_renders_output(tmp_path, monkeypatch):
    ex = _executor(tmp_path, monkeypatch)
    ex.registry.register(Tool(name="file_list", description="t", category=ToolCategory.FILE_SYSTEM, parameters=[],
                              handler=lambda p: ToolResult(True, {"entries": [{"name": "a.txt", "type": "file"}]}),
                              requires_permission=False))
    assert "a.txt" in ex._process_sync("show my desktop").content


def test_verifier_flips_missing_file_write(tmp_path):
    res = ToolResult(success=True, output={})
    assert "does not exist" in verify_result("file_write", {"path": str(tmp_path / "nope.txt")}, res)
    ok = tmp_path / "yes.txt"
    ok.write_text("x")
    assert verify_result("file_write", {"path": str(ok)}, res) is None
    assert "still exists" in verify_result("file_delete", {"path": str(ok)}, res)
    assert "file_move" in VERIFIERS


class _Clock:
    """Stands in for the time module: sleeping advances the clock, so retry limits run instantly."""
    def __init__(self):
        self.now = 0.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    fake = _Clock()
    monkeypatch.setattr(verifiers, "time", fake)
    return fake


def _verify_write(path, content):
    return verify_result("file_write", {"path": str(path), "content": content}, ToolResult(True, {}))


@pytest.mark.parametrize("text", ["", "line1\nline2\r\n", "مرحبا 👋"])
def test_file_write_with_exact_content_passes(tmp_path, text):
    f = tmp_path / "f.txt"
    f.write_bytes(text.encode("utf-8"))
    assert _verify_write(f, text) is None


@pytest.mark.parametrize("on_disk,problem", [
    (b"", "partial write, 0 of 5 bytes"),
    (b"hel", "partial write, 3 of 5 bytes"),
    (b"hellX", "do not match"),  # same size: only a content check sees it
    (b"hello!", "do not match"),
])
def test_file_write_tells_partial_from_corrupted(tmp_path, on_disk, problem):
    f = tmp_path / "f.txt"
    f.write_bytes(on_disk)
    detail = _verify_write(f, "hello")
    assert problem in detail and "hello" not in detail  # file content never reaches the error or the log


def test_file_write_to_a_folder_path_fails(tmp_path):
    assert "is not a file" in _verify_write(tmp_path, "hello")


def _locked_reads(monkeypatch, failures):
    """Path.read_bytes raises like a locked file for the first ``failures`` calls; returns the call list."""
    real, calls = Path.read_bytes, []

    def read_bytes(self):
        calls.append(self)
        if len(calls) <= failures:
            raise PermissionError("locked by another process")
        return real(self)
    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    return calls


def test_file_write_read_back_survives_a_brief_lock(tmp_path, monkeypatch, clock):
    f = tmp_path / "f.txt"
    f.write_bytes(b"hello")
    calls = _locked_reads(monkeypatch, failures=2)
    assert _verify_write(f, "hello") is None and len(calls) == 3


def test_file_write_read_back_gives_up_after_four_tries(tmp_path, monkeypatch, clock):
    f = tmp_path / "f.txt"
    f.write_bytes(b"hello")
    calls = _locked_reads(monkeypatch, failures=99)
    assert "could not be read back" in _verify_write(f, "hello")
    assert len(calls) == 4 and clock.now <= 1.0


def test_partial_write_is_reported_unverified_by_the_executor(tmp_path, monkeypatch):
    ex = _executor(tmp_path, monkeypatch)

    def half_write(p):
        Path(p["path"]).write_bytes(b"hel")
        return ToolResult(True, {"path": p["path"]})
    ex.registry.register(Tool(name="file_write", description="t", category=ToolCategory.FILE_SYSTEM, parameters=[],
                              handler=half_write, requires_permission=False))
    res = ex._execute_tool("file_write", {"path": str(tmp_path / "f.txt"), "content": "hello"})
    assert not res.success and "partial write" in res.error and res.output["verified"] is False


def test_file_move_tells_full_from_partial(tmp_path):
    src, dst = tmp_path / "a.txt", tmp_path / "b.txt"
    dst.write_text("x")
    args = {"source": str(src), "destination": str(dst)}
    assert verify_result("file_move", args, ToolResult(True, {})) is None
    src.write_text("x")
    assert "partial move" in verify_result("file_move", args, ToolResult(True, {}))


@pytest.mark.parametrize("closed,partial", [(2, True), (0, False)])
def test_app_close_gives_up_and_tells_partial_from_none(monkeypatch, clock, closed, partial):
    monkeypatch.setattr("psutil.process_iter", lambda attrs: [SimpleNamespace(info={"name": "notepad.exe"})])
    detail = verify_result("app_close", {"app_name": "notepad"}, ToolResult(True, {"count": closed}))
    assert "still running" in detail and ("partial close, 2" in detail) is partial
    assert clock.now <= 1.75


def test_app_open_gives_up_when_the_process_never_appears(monkeypatch, clock):
    monkeypatch.setattr(verifiers.shutil, "which", lambda name: "C:/bin/ghostapp.exe")
    monkeypatch.setattr("psutil.process_iter", lambda attrs: [])
    assert "no running process" in verify_result("app_open", {"app_name": "ghostapp"}, ToolResult(True, {}))
    assert clock.now <= 2.25


def test_verifier_failure_flips_result_and_counts(tmp_path, monkeypatch):
    ex = _executor(tmp_path, monkeypatch)
    ex.registry.register(Tool(name="file_write", description="t", category=ToolCategory.FILE_SYSTEM, parameters=[],
                              handler=lambda p: ToolResult(True, {"path": p["path"]}), requires_permission=False))
    res = ex._execute_tool("file_write", {"path": str(tmp_path / "ghost.txt")})
    assert not res.success and "Verification failed" in res.error
    assert ex._turn_outcomes == [("file_write", False)]


def test_transient_error_retried_once_for_read_only_tool(tmp_path, monkeypatch):
    ex = _executor(tmp_path, monkeypatch)
    monkeypatch.setattr(executor_mod.time, "sleep", lambda s: None)
    calls = []

    def handler(p):
        calls.append(1)
        return ToolResult(len(calls) > 1, {"ok": 1}, error=None if len(calls) > 1 else "operation timed out")
    ex.registry.register(Tool(name="file_list", description="t", category=ToolCategory.FILE_SYSTEM, parameters=[],
                              handler=handler, requires_permission=False))
    assert ex._execute_tool("file_list", {}).success and len(calls) == 2
    calls.clear()
    ex.registry.register(Tool(name="media_control", description="t", category=ToolCategory.SYSTEM, parameters=[],
                              handler=lambda p: (calls.append(1), ToolResult(False, None, error="timed out"))[1],
                              requires_permission=False))
    ex._execute_tool("media_control", {})
    assert len(calls) == 1  # not idempotent: never retried


def test_failure_prompt_allows_one_alternative_then_stops():
    first = tool_result_prompt("file_search", "Error: x", False, failures=1)
    second = tool_result_prompt("file_search", "Error: x", False, failures=2)
    assert "try ONE" in first and "try ONE" not in second


def test_services_never_import_pyside6():
    code = "import sys, src.services, src.services.voice_service, src.services.telegram_service; print('PySide6' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


@pytest.mark.parametrize("text", ["Close settings", "close settings", "hide settings", "اغلق الاعدادات"])
def test_close_settings_does_not_open_settings(text):
    intent = match_local_intent(text) or {}
    assert (intent.get("tool_input") or {}).get("action") != "open_settings"


@pytest.mark.parametrize("text", ["Close New desktop", "close virtual desktop", "close desktop",
                                  "Close window settings", "close tab"])
def test_close_desktop_window_tab_not_app_close(text):
    assert (match_local_intent(text) or {}).get("tool_name") != "app_close"


def test_telegram_polling_backoff_and_deduped_logs(monkeypatch, caplog):
    import logging
    import src.services.telegram_service as ts

    listener = ts.TelegramRemoteListener(bot_token="123:abc", allowed_chat_id="1")
    sleeps, calls = [], {"n": 0}

    class _Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'{"ok": true, "result": []}'

    def fake_urlopen(*a, **k):
        calls["n"] += 1
        if calls["n"] <= 5:
            raise OSError("getaddrinfo failed")
        listener.stop()
        return _Resp()

    monkeypatch.setattr(ts.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(ts.time, "sleep", sleeps.append)
    monkeypatch.setattr(ts, "save_update_offset", lambda *a: None)
    with caplog.at_level(logging.DEBUG, logger=ts.logger.name):
        listener.run()

    assert sleeps == [1.0, 2.0, 5.0, 15.0, 15.0]
    assert sum("connection lost" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING) == 1
    assert sum("restored" in r.getMessage() for r in caplog.records if r.levelno == logging.INFO) == 1


@pytest.mark.parametrize("p", ["لا ترسل لقطة شاشة", "don't send a screenshot", "no screenshot", "do not take a screenshot please"])
def test_negated_screenshot_does_not_trigger(p):
    r = match_local_intent(p)
    assert not r or r.get("tool_name") != "capture_and_inspect_screen"


def test_screenshot_still_triggers():
    assert match_local_intent("take a screenshot")["tool_name"] == "capture_and_inspect_screen"


@pytest.mark.parametrize("p", ["play", "pause"])
def test_standalone_play_pause_local(p):
    r = match_local_intent(p)
    assert r["tool_name"] == "media_control" and r["tool_input"]["action"] == "play_pause"


@pytest.mark.parametrize("text,payload,msg", [
    ("copy: hello world", "hello world", "Copied to clipboard (11 chars)."),
    ("copy hello world", "hello world", "Copied to clipboard (11 chars)."),
    ("copy to clipboard: a\n  b", "a\n  b", "Copied to clipboard (5 chars)."),
    ("انسخ: مرحبا", "مرحبا", "تم نسخ النص إلى الحافظة (5 حرفاً)."),
    ("انسخ هذا النص الى الحافظة\nmultiline\ntext", "multiline\ntext", "تم نسخ النص إلى الحافظة (14 حرفاً)."),
])
def test_copy_shortcut(text, payload, msg):
    intent = match_local_intent(text)
    assert intent["tool_name"] == "clipboard_manager"
    assert intent["tool_input"] == {"action": "set", "text": payload}
    assert intent["render"](None) == msg


@pytest.mark.parametrize("text", [
    "copy file a.txt to b.txt", "انسخ ملف التقرير", "copy the last reply", "copy my last message",
    "انسخ آخر رسالة", "انسخ الرد", "copy", "انسخ", "copy:", "copy to clipboard", "انسخ هذا النص الى الحافظة",
])
def test_copy_shortcut_guards(text):
    intent = match_local_intent(text)
    assert not intent or intent["tool_input"].get("action") != "set"


@pytest.mark.parametrize("text", [
    "افحص حاسوبي بالكامل ان كان ما زال يحتوي على ملفات صوتيه",
    "هل تفهم الامر افحص حاسوبي بالكامل ان كان ما زال يحتوي على ملفات صوتيه",
    "ملفات صوتية",
])
def test_arabic_audio_files_not_volume(text):
    intent = match_local_intent(text)
    assert not intent or intent.get("tool_input", {}).get("action", "").startswith("volume") is False


@pytest.mark.parametrize("text,action", [
    ("علي الصوت", "volume_up"), ("ارفع الصوت", "volume_up"), ("زود الصوت", "volume_up"),
    ("خفض الصوت", "volume_down"), ("وطي الصوت", "volume_down"), ("اكتم الصوت", "volume_mute"),
])
def test_arabic_volume_commands_still_route(text, action):
    assert match_local_intent(text)["tool_input"] == {"action": action}


@pytest.mark.parametrize("text,action,word", [
    ("شغل البلوتوث", "bluetooth_on", "تشغيل"), ("افتح البلوتوث", "bluetooth_on", "تشغيل"),
    ("اطفئ البلوتوث", "bluetooth_off", "إيقاف"), ("اوقف البلوتوث", "bluetooth_off", "إيقاف"),
    ("طفي البلوتوث", "bluetooth_off", "إيقاف"), ("شغل الواي فاي", "wifi_on", "تشغيل"),
    ("اطفئ الواي فاي", "wifi_off", "إيقاف"), ("اوقف الواي فاي", "wifi_off", "إيقاف"),
    ("turn on bluetooth", "bluetooth_on", "Bluetooth turned on"), ("turn off bluetooth", "bluetooth_off", "Bluetooth turned off"),
    ("bluetooth on", "bluetooth_on", "on"), ("bluetooth off", "bluetooth_off", "off"),
    ("turn on wifi", "wifi_on", "Wi-Fi turned on"), ("turn off wifi", "wifi_off", "Wi-Fi turned off"),
    ("wifi on", "wifi_on", "on"), ("wifi off", "wifi_off", "off"), ("turn off the wi-fi", "wifi_off", "off"),
])
def test_wifi_bluetooth_toggles_route(text, action, word):
    intent = match_local_intent(text)
    assert intent["tool_name"] == "network_control" and intent["tool_input"] == {"action": action}
    assert word in intent["confirmation"]


@pytest.mark.parametrize("text", [
    "ابحث في بريدي عن رسالة فيها بلوتوث", "لماذا لا يعمل الواي فاي", "check my wifi password",
    "why is my wifi not working", "turn on bluetooth and wifi", "شغل البلوتوث والواي فاي",
    "wifi", "bluetooth devices", "what is bluetooth", "ابحث عن سطوع الشاشة ثم ارفع الصوت في الملف",
    "display 5 items from my downloads folder",
])
def test_wifi_bluetooth_negatives_fall_through(text):
    intent = match_local_intent(text)
    assert not intent or intent["tool_name"] != "network_control"
    assert not intent or intent.get("tool_input", {}).get("action", "").startswith(("set_brightness", "brightness")) is False


@pytest.mark.parametrize("text,action", [
    ("ارفع السطوع", "brightness_up"), ("خفض السطوع", "brightness_down"),
    ("increase brightness", "brightness_up"), ("decrease brightness", "brightness_down"),
    ("brightness 50", "set_brightness"), ("السطوع 50", "set_brightness"),
])
def test_brightness_short_commands_route(text, action):
    assert match_local_intent(text)["tool_input"]["action"] == action


@pytest.mark.parametrize("text", [
    "قم بتشغيل البلوتوث و ارسل لقطة شاشة",
    "turn on bluetooth and take a screenshot",
    "take a screenshot then send it",
])
def test_compound_screenshot_requests_fall_through_to_llm(text):
    assert match_local_intent(text) is None


def test_plain_screenshot_still_routes():
    assert match_local_intent("take a screenshot")["tool_name"] == "capture_and_inspect_screen"
