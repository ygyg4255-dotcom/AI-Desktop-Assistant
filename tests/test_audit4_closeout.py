"""Audit 4 close-out: hard daily budget (M2), wake word before Groq (M3), archive cap and forget (M6), redacted file
names and approval prompts, short ultron.log lines (L5), and the camera recovery hint. No network, mic or camera."""
import inspect
import io
import json
import re
import sys
import time
import types
from datetime import date
from unittest.mock import MagicMock

import numpy as np
import pytest

import main
from src.agent.approvals import ApprovalManager
from src.agent.control_intents import ControlHandler
from src.agent.executor import AgentExecutor, describe_provider_error
from src.agent.memory import ConversationMemory
from src.agent.permissions import is_sensitive_path
from src.agent.tools import ToolResult
from src.config import settings
from src.config.paths import runtime_file
from src.services import ai_client, camera_service, memory_service, openai_compat, usage_tracker, wake_gate
from src.services import telegram_service as tg
from src.services.camera_service import CameraService
from src.services.voice_service import SpeechRecognitionListener
from src.services.wake_gate import ACTION_RUN, WakeGate, strip_wake_word

TOKEN = "123456789:AAEhBP0av28vWbRYVqzcAbCdEfGhIjKlMnO"
API_KEY = "sk-ant-api03-" + "a1B2" * 10
PAYLOAD = {"max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}
MILLION = {"input_tokens": 1_000_000}  # $2 on claude-sonnet-5-5


@pytest.fixture
def env(tmp_path, monkeypatch):
    path = tmp_path / "conf" / ".env"
    path.parent.mkdir()
    monkeypatch.setattr(settings, "resolve_env_path", lambda data_dir=None: path)
    monkeypatch.delenv("ALTRON_DAILY_BUDGET_USD", raising=False)
    settings.invalidate_config_cache()
    yield path
    settings.invalidate_config_cache()


# --- M2: verified prices (platform.claude.com and developers.openai.com, read 2026-12-23) -------------------

@pytest.mark.parametrize("model,price", [  # USD per million tokens: input, output, cache read
    ("claude-opus-5-6", (4, 20, 0.20)), ("claude-opus-5-5", (4, 20, 0.20)), ("claude-opus-5", (5, 25, 0.50)),
    ("claude-opus-4-8", (5, 25, 0.50)), ("claude-opus-4-5-20251101", (5, 25, 0.50)), ("claude-opus-4-1-20250805", (15, 75, 1.50)),
    ("claude-sonnet-5-6", (2, 10, 0.10)), ("claude-sonnet-5-5", (2, 10, 0.10)), ("claude-sonnet-5", (2, 10, 0.20)),
    ("claude-sonnet-4-5-20250929", (3, 15, 0.30)), ("claude-haiku-4-5-20251001", (1, 5, 0.10)),
    ("claude-fable-5-2", (8, 40, 0.20)), ("claude-fable-5-1", (10, 50, 0.25)), ("claude-fable-5", (10, 50, 1.00)),
    ("gpt-4o-mini", (0.15, 0.60, 0.075)),
])
def test_verified_prices(model, price):
    def cost(*tokens):
        return usage_tracker.estimate_cost(model, *tokens)
    assert (cost(1_000_000, 0, 0, 0), cost(0, 0, 0, 1_000_000), cost(0, 0, 1_000_000, 0)) == pytest.approx(price)
    assert cost(0, 1_000_000, 0, 0) == pytest.approx(price[0] * 1.25)  # 5-minute cache write


def test_haiku_5_5_costs_more_above_100k_prompt_tokens():
    def cost(*tokens):
        return usage_tracker.estimate_cost("claude-haiku-5-5", *tokens)
    assert cost(100_000, 0, 0, 1000) == pytest.approx((100_000 * 0.10 + 1000 * 0.50) / 1e6)
    assert cost(1, 40_000, 60_000, 1000) == pytest.approx((0.50 + 40_000 * 0.625 + 60_000 * 0.05 + 1000 * 2.50) / 1e6)


def test_unlisted_models_are_never_counted_as_free():
    assert usage_tracker.estimate_cost("claude-opus-9", 1_000_000, 0, 0, 0) == pytest.approx(15)  # dearest known opus
    assert usage_tracker.estimate_cost("some-new-model", 1_000_000, 0, 0, 0) == pytest.approx(3)


# --- M2: the cap refuses calls ------------------------------------------------------------------------------

class _Resp(io.BytesIO):
    def __init__(self, payload):
        super().__init__(json.dumps(payload).encode())


ANSWER = {"content": [{"type": "text", "text": "ok"}], "usage": MILLION}
OPENAI_ANSWER = {"choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": 1_000_000}}


@pytest.fixture
def net(env, monkeypatch):
    """Counts requests that would leave the PC. Every counter starts empty."""
    monkeypatch.setattr(usage_tracker, "_seen", ("", 0.0), raising=False)
    monkeypatch.setattr(usage_tracker, "_last_budget", 0.0, raising=False)
    sent = []

    def anthropic(req, timeout=None):
        sent.append("anthropic")
        return _Resp(ANSWER)

    class Opener:
        def open(self, req, timeout=None):
            sent.append("openai-compatible")
            return _Resp(OPENAI_ANSWER)
    monkeypatch.setattr(ai_client.urllib.request, "urlopen", anthropic)
    monkeypatch.setattr(openai_compat.urllib.request, "build_opener", lambda *a: Opener())
    return sent


def _budget(env, value):
    env.write_text(f"ALTRON_DAILY_BUDGET_USD={value}\n", encoding="utf-8")
    settings.invalidate_config_cache()


def _claude():
    return ai_client.AIClient(api_key="k", model="claude-sonnet-5-5")


def _openai(provider="openai", url=""):
    return openai_compat.OpenAICompatClient(provider, url, "k", "gpt-4o-mini" if provider == "openai" else "llama3")


@pytest.mark.parametrize("call", [
    lambda: _claude().make_tool_request(PAYLOAD), lambda: _claude().stream_tool_request(PAYLOAD),
    lambda: _openai().make_tool_request(PAYLOAD), lambda: _openai().stream_tool_request(PAYLOAD)])
def test_every_paid_call_is_refused_once_the_budget_is_reached(env, net, call):
    _budget(env, "2")
    usage_tracker.record("claude-sonnet-5-5", MILLION)  # exactly $2
    with pytest.raises(usage_tracker.BudgetError, match="2.00"):
        call()
    assert net == []


def test_calls_run_until_the_budget_is_reached(env, net):
    _budget(env, "3")
    client = _claude()
    client.make_tool_request(PAYLOAD)  # $2 spent
    client.make_tool_request(PAYLOAD)  # started below the cap: $4 spent
    with pytest.raises(usage_tracker.BudgetError):
        client.make_tool_request(PAYLOAD)
    assert len(net) == 2


def test_raising_the_budget_or_a_new_day_allows_calls_again(env, net, monkeypatch):
    _budget(env, "1")
    usage_tracker.record("claude-sonnet-5-5", MILLION)
    with pytest.raises(usage_tracker.BudgetError):
        _claude().make_tool_request(PAYLOAD)
    _budget(env, "10")
    _claude().make_tool_request(PAYLOAD)
    _budget(env, "1")

    class Tomorrow(date):
        @classmethod
        def today(cls):
            return date.fromordinal(date.today().toordinal() + 1)
    monkeypatch.setattr(usage_tracker, "date", Tomorrow)
    _claude().make_tool_request(PAYLOAD)
    assert len(net) == 2


@pytest.mark.parametrize("value", ["", "0", "-1"])
def test_no_budget_means_no_cap(env, net, value):
    _budget(env, value)
    usage_tracker.record("claude-sonnet-5-5", {"input_tokens": 500_000_000})
    _claude().make_tool_request(PAYLOAD)
    assert net == ["anthropic"]


def test_local_ollama_is_free_and_never_blocked(env, net):
    _budget(env, "1")
    _openai("ollama", "http://127.0.0.1:11434").make_tool_request(PAYLOAD)
    assert usage_tracker.today_cost() == 0
    usage_tracker.record("claude-sonnet-5-5", MILLION)
    _openai("ollama", "http://127.0.0.1:11434").make_tool_request(PAYLOAD)
    assert len(net) == 2


@pytest.mark.parametrize("value", ["5 USD", "$5", "nan"])
def test_a_budget_that_is_not_a_number_refuses_calls_instead_of_removing_the_cap(env, net, value):
    _budget(env, value)
    with pytest.raises(usage_tracker.BudgetError, match="not a number"):
        _claude().make_tool_request(PAYLOAD)
    usage_tracker.record("claude-sonnet-5-5", MILLION)
    assert net == [] and "not a number" in usage_tracker.summarize(1)["notice"]


def test_locked_env_keeps_the_last_known_budget(env, net):
    _budget(env, "1")
    _claude().make_tool_request(PAYLOAD)
    env.write_bytes(b"\xff\xfe")  # unreadable
    with pytest.raises(usage_tracker.BudgetError):
        _claude().make_tool_request(PAYLOAD)


def test_spending_still_counts_while_the_usage_file_is_unusable(env, net, monkeypatch):
    _budget(env, "1")

    def locked(*a):
        raise PermissionError(13, "in use")
    monkeypatch.setattr(usage_tracker, "_load", locked)
    _claude().make_tool_request(PAYLOAD)
    with pytest.raises(usage_tracker.BudgetError):
        _claude().make_tool_request(PAYLOAD)
    assert len(net) == 1


def _executor(tmp_path, client=None, origin="hud"):
    ex = AgentExecutor(ai_client=client or MagicMock(), database=None,
                       approvals=ApprovalManager(dispatch=lambda fn: fn(), pin_hash=lambda: ""),
                       memory=ConversationMemory(memory_file=tmp_path / "memory.json"))
    ex._origin = origin
    return ex


def test_the_user_is_told_why_the_ai_stopped(env, net, tmp_path):
    _budget(env, "1")
    usage_tracker.record("claude-sonnet-5-5", MILLION)
    res = _executor(tmp_path, _claude())._process_sync("write me a short poem about rain")
    assert res.success is False and "spending limit" in res.content and "ALTRON_DAILY_BUDGET_USD" in res.content
    assert net == []
    with pytest.raises(usage_tracker.BudgetError) as err:
        _claude().make_tool_request(PAYLOAD)
    assert "الإنفاق" in describe_provider_error(err.value, arabic=True)


# --- M3: the wake word is checked on this PC before anything is uploaded ------------------------------------

class _Groq:
    enabled = True

    def __init__(self, text="Ultron, open the browser"):
        self.text, self.uploads = text, 0

    def transcribe(self, pcm):
        self.uploads += 1
        return self.text


class _Whisper:
    def __init__(self, text):
        self.text, self.calls = text, 0

    def transcribe(self, samples, beam_size=1):
        self.calls += 1
        return [types.SimpleNamespace(text=self.text)], None


def _listener(local, groq=None, gate=None):
    listener = SpeechRecognitionListener(wake_gate=gate or WakeGate())
    listener._groq = groq or _Groq()
    listener._whisper_model = _Whisper(local) if local is not None else None
    return listener


def _hear(listener):
    return listener._transcribe(b"\0\0", np.zeros(1, np.float32))


def test_speech_without_the_wake_word_never_leaves_the_pc(env):
    listener = _listener("I will call you after dinner")
    assert _hear(listener) == "I will call you after dinner"
    assert listener._groq.uploads == 0


@pytest.mark.parametrize("local", ["Ultron, open the browser", "Altron, open the browser.", "Alt-Run, open the browser",
                                   "الديرون افتح المتصفح", "ألتر افتح المتصفح"])  # what the local model really wrote
def test_wake_word_or_a_near_miss_is_sent_to_groq(env, local):
    listener = _listener(local)
    assert _hear(listener) == "Ultron, open the browser"
    assert (listener._groq.uploads, listener._whisper_model.calls) == (1, 1)


@pytest.mark.parametrize("text", ["", "كم الساعة الآن يا أحمد", "التلفزيون مرتفع الصوت", "The election results are in.",
                                  "Although it rained", "Hello, how are you?", "سأذهب إلى السوق", "I told Ultron yesterday"])
def test_ordinary_speech_does_not_sound_like_the_wake_word(text):
    assert wake_gate.sounds_like_wake_word(text) is False


def test_altron_is_accepted_as_the_wake_word():
    assert strip_wake_word("Altron, open the browser.") == (True, "open the browser")


@pytest.mark.parametrize("cloud", ["Ultra, open the browser", "", None])
def test_local_text_is_kept_when_groq_loses_the_wake_word_or_fails(env, cloud):
    listener = _listener("Ultron, open the browser", _Groq(cloud))
    assert _hear(listener) == "Ultron, open the browser" and listener._whisper_model.calls == 1


def test_hotkey_and_follow_up_speech_go_straight_to_groq_once(env):
    gate = WakeGate()
    gate.arm_direct()
    listener = _listener("open the browser", _Groq("open the browser"), gate)
    assert _hear(listener) == "open the browser" and listener._whisper_model.calls == 0
    decision = gate.evaluate("open the browser")  # the check above must not use up the Alt+R press
    assert decision.action == ACTION_RUN and decision.bypassed
    _hear(listener)
    assert listener._groq.uploads == 1  # the press covers one utterance only


def test_wake_word_turned_off_sends_everything(env):
    listener = _listener("hello there", gate=WakeGate(require_wake_word=False))
    _hear(listener)
    assert (listener._groq.uploads, listener._whisper_model.calls) == (1, 0)


def test_without_a_local_model_nothing_is_uploaded_and_the_log_says_why(env, caplog):
    listener = _listener(None)
    assert _hear(listener) == "" and listener._groq.uploads == 0
    assert "no local Whisper model" in caplog.text and "Alt+R" in caplog.text


def test_without_groq_speech_is_transcribed_once(env):
    groq = _Groq(None)
    groq.enabled = False
    listener = _listener("hello there", groq)
    assert _hear(listener) == "hello there" and listener._whisper_model.calls == 1


def test_main_gives_the_listener_its_wake_gate():
    assert "SpeechRecognitionListener(wake_gate=wake_gate)" in inspect.getsource(main.main)


# --- M6: conversation archive -------------------------------------------------------------------------------

def _archive_files(folder):
    return sorted(folder.glob("conversations_archive.jsonl*"))


def test_archive_size_is_capped_and_recent_turns_stay_searchable(tmp_path, monkeypatch):
    monkeypatch.setattr(memory_service, "MAX_ARCHIVE_BYTES", 2000, raising=False)
    path = tmp_path / memory_service.ARCHIVE_FILENAME
    for i in range(100):
        memory_service.append_turn("user", f"turn number{i} " + "x" * 50, path)
    files = _archive_files(tmp_path)
    assert len(files) == 2 and sum(f.stat().st_size for f in files) < 2 * 2200
    assert memory_service.search("number99", path=path) and memory_service.search("number0", path=path) == []
    hits = memory_service.search("turn", limit=100, path=path)  # both files, newest first
    assert [h["text"].split()[1] for h in hits] == [f"number{i}" for i in range(99, 99 - len(hits), -1)]
    assert len(hits) > len(path.read_text(encoding="utf-8").splitlines())
    assert all(is_sensitive_path(str(runtime_file(f.name))) for f in files)


def test_a_turn_is_still_archived_when_rotation_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(memory_service, "MAX_ARCHIVE_BYTES", 10, raising=False)
    path = tmp_path / memory_service.ARCHIVE_FILENAME
    memory_service.append_turn("user", "first", path)

    def in_use(*a):
        raise PermissionError("in use")
    monkeypatch.setattr(memory_service.os, "replace", in_use)
    memory_service.append_turn("user", "second", path)
    assert len(memory_service.search("first", path=path)) == len(memory_service.search("second", path=path)) == 1


def _forget(tmp_path, monkeypatch, text="forget everything"):
    monkeypatch.setattr(memory_service, "MAX_ARCHIVE_BYTES", 10, raising=False)
    ex = _executor(tmp_path)
    for i in range(3):
        ex._remember("user", f"private {i}")
    assert len(_archive_files(tmp_path)) == 2
    return ControlHandler(ex.clear_history, lambda: None, lambda: None, lambda: None), text


def test_forget_everything_deletes_the_archive_and_its_old_copy(tmp_path, monkeypatch):
    handler, text = _forget(tmp_path, monkeypatch)
    assert "cleared" in handler.handle(text) and _archive_files(tmp_path) == []


def test_forget_does_not_claim_success_when_the_archive_is_locked(tmp_path, monkeypatch):
    handler, text = _forget(tmp_path, monkeypatch)

    def locked(self, missing_ok=False):
        raise PermissionError("in use")
    monkeypatch.setattr(memory_service.Path, "unlink", locked)
    reply = handler.handle(text)
    assert "couldn't" in reply and "Done" not in reply


# --- L5: Telegram file names and approval prompts -----------------------------------------------------------

@pytest.mark.parametrize("name,sent", [
    (f"notes {API_KEY}.txt", "notes sk-ant-redacted.txt"), ("password=hunter22.pdf", "password=redacted.pdf"),
    (f"key.{API_KEY}", "key.sk-ant-redacted"), ("تقرير نهائي (2).pdf", "تقرير نهائي (2).pdf")])
def test_uploaded_file_names_are_redacted(tmp_path, monkeypatch, name, sent):
    names = []

    class Session:
        def post(self, url, data=None, files=None, **k):
            names.extend(f[0] for f in files.values())
            return types.SimpleNamespace(json=lambda: {"ok": True})
    monkeypatch.setattr(tg, "_session", Session)
    monkeypatch.setattr(tg, "resolve_credentials", lambda token=None, chat_id=None: (TOKEN, "1"))
    path = tmp_path / name
    path.write_text("x", encoding="utf-8")
    assert tg.send_telegram_document(str(path)) is True and names == [sent]


PROMPTS = [
    ("file_delete", {"path": f"C:/x/{API_KEY}.txt"}, ""),
    ("file_move", {"source": "a.txt", "destination": f"C:/{API_KEY}/a.txt"}, ""),
    ("gmail_send_email", {"to": f"{API_KEY}@x.com", "subject": f"s {API_KEY}", "body": f"token {API_KEY}"}, ""),
    ("terminal_execute", {"command": "del a.txt", "summary": f"uses {API_KEY}"}, ""),
    ("schedule_task", {"action_name": "file_delete", "action_args": {"path": f"{API_KEY}.txt"}, "run_at_or_delay": API_KEY}, ""),
    ("web_fetch", {}, "Fetch https://x.com/?k=" + "p" * 260 + API_KEY),  # the 300-character cut falls inside the key
]


@pytest.mark.parametrize("pin", [False, True])
@pytest.mark.parametrize("tool,args,summary", PROMPTS)
def test_approval_prompts_are_redacted_but_the_real_call_is_unchanged(tool, args, summary, pin):
    calls, ran = [], []
    api = types.SimpleNamespace(call=lambda method, payload: calls.append(payload) or {"ok": True, "result": {"message_id": 5}})
    mgr = ApprovalManager(runner=lambda t, a: ran.append(a) or ToolResult(success=True, output={}),
                          dispatch=lambda fn: fn(), pin_hash=lambda: "configured" if pin else "")
    bridge = tg.TelegramApprovalBridge(mgr, api, "1", dispatch=lambda fn: fn())
    mgr.add_listener(lambda event, req: bridge.send_request(req) if event == "created" else bridge.on_resolved(req))
    rid = mgr.create_request(tool, args, channel="telegram", summary=summary)
    assert "a1B2" not in mgr.get(rid).summary  # the HUD card and the HUD log use this text
    if not pin:
        mgr.resolve(rid, True, "telegram", mgr.get(rid).args_hash)
        assert ran == [args]
    assert calls and "a1B2" not in json.dumps(calls)


# --- L5: ultron.log keeps no replies and no pending payloads ------------------------------------------------

def test_replies_are_logged_by_length_only(caplog, monkeypatch):
    monkeypatch.setattr(main, "update_hud_status", lambda **k: None)
    with caplog.at_level("DEBUG"):
        main.on_resume_complete(types.SimpleNamespace(content="PRIVATE reply", error=None), "hud")
    assert "PRIVATE" not in caplog.text and "13 characters" in caplog.text


def test_no_log_line_in_main_prints_a_reply():
    lines = [line for line in inspect.getsource(main).splitlines() if re.search(r"logger\.\w+\(.*\.content", line)]
    assert lines == []


@pytest.mark.parametrize("tool,args,kept", [
    ("terminal_execute", {"command": "Remove-Item a.txt; echo PRIVATE-NOTE"}, "delete files"),
    ("schedule_task", {"action_name": "gmail_send_email", "action_args": {"body": "PRIVATE-NOTE"}}, "gmail_send_email")])
def test_pending_approval_payload_is_not_logged(tmp_path, caplog, tool, args, kept):
    ex = _executor(tmp_path)
    with caplog.at_level("DEBUG"):
        ex._request_approval(tool, args, ToolResult(success=False, output=None, requires_permission=True))
    assert "PRIVATE-NOTE" not in caplog.text and tool in caplog.text and kept in caplog.text
    (card,) = ex.approvals.list_pending()
    assert "PRIVATE-NOTE" in card["args_preview"]  # the HUD card still shows what is being approved


# --- Camera: say why it stopped and how to get it back ------------------------------------------------------

@pytest.fixture
def camera(monkeypatch):
    class Cap:
        def __init__(self, *a):
            pass

        def isOpened(self):
            return True

        def read(self):
            return True, np.zeros((4, 4, 3), np.uint8)

        def release(self):
            pass
    monkeypatch.setitem(sys.modules, "cv2", types.SimpleNamespace(VideoCapture=Cap, CAP_DSHOW=0))
    svc = CameraService(fps=500, snapshot_interval=0.0)
    svc.toasts = []
    monkeypatch.setattr(camera_service, "push_hud_toast", svc.toasts.append, raising=False)
    yield svc
    svc.stop()


def _wait_until_stopped(svc):
    thread = svc._thread
    thread.join(3)
    assert not thread.is_alive() and svc.is_running is False


@pytest.mark.parametrize("lang,command", [("en", "start camera"), ("ar", "شغل الكاميرا")])
def test_camera_stopped_by_a_locked_env_says_how_to_recover_and_stays_off(env, camera, monkeypatch, lang, command):
    monkeypatch.setattr(camera_service, "lang_from_setting", lambda: lang, raising=False)
    assert camera.start() is True and camera.wait_for_frame(2.0)
    env.write_bytes(b"\xff\xfe")
    _wait_until_stopped(camera)
    assert ".env" in camera.last_error and command in camera.last_error
    assert camera.toasts == [camera.last_error]
    env.write_text("A=1\n", encoding="utf-8")
    settings.invalidate_config_cache()
    time.sleep(0.05)
    assert camera.is_running is False and command in camera.last_error  # readable again: still off, hint still shown
    assert camera.start() is True and camera.last_error == ""


def test_switching_the_camera_off_yourself_shows_no_alert(env, camera):
    assert camera.start() is True and camera.wait_for_frame(2.0)
    env.write_text("ALTRON_ALLOW_CAMERA=false\n", encoding="utf-8")
    settings.invalidate_config_cache()
    _wait_until_stopped(camera)
    assert camera.toasts == [] and "Settings" in camera.last_error


@pytest.mark.parametrize("command,part", [("start camera", "cannot be read"), ("شغل الكاميرا", "تعذرت قراءة")])
def test_failed_camera_start_names_the_locked_env(env, command, part):
    env.write_bytes(b"\xff\xfe")
    handler = ControlHandler(lambda: None, lambda: None, lambda: None, lambda: None, start_camera=lambda: False)
    reply = handler.handle(command)
    assert ".env" in reply and part in reply


def test_hud_shows_the_camera_reason():
    js = (settings._PROJECT_ROOT / "ui" / "app.js").read_text(encoding="utf-8")
    assert "s.camera.error" in js
    assert runtime_file("x").parent != settings._PROJECT_ROOT  # this file never writes into the project
