"""Audit 4 hardening: single instance (H3), atomic .env and fail-closed approvals (M1), no tool payloads in the
log (M4), redacted Telegram replies (L5), corrupt or locked state files (M5)."""
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

import ui_server
from src.agent.approvals import APPROVED, PENDING, ApprovalManager
from src.agent.executor import AgentStep
from src.agent.tools import Tool, ToolCategory, ToolResult
from src.agent.history import PersistentHistory
from src.agent.tools import create_default_registry
from src.agent.tools import system as system_tools
from src.config import capabilities, health, settings
from src.config.paths import runtime_file
from src.security import pin as pin_mod
from src.security.pin import configured_hash as real_configured_hash  # conftest patches the module attribute
from src.services import habit_tracker, recipes, routines, scheduler as sch, telegram_service as tg, usage_tracker
from src.services import network_service, notes_service
from src.services.camera_service import CameraService
from src.services.notes_service import NotesError, NotesService
from src.services.reminder_service import ReminderService
from src.services.scheduler import SchedulerService
from src.storage.sqlite_util import connect_closing

real_resolve_env_path = settings.resolve_env_path  # conftest patches the module attribute
ROOT = Path(__file__).resolve().parent.parent
PIN = "7391"
HASH = pin_mod.hash_pin(PIN, iterations=1000)
TOKEN = "123456789:AAEhBP0av28vWbRYVqzcAbCdEfGhIjKlMnO"
API_KEY = "sk-ant-api03-" + "a1B2" * 10
BASE = "http://127.0.0.1:5000"


# --- H3: one instance ----------------------------------------------------------------------

@pytest.fixture
def mutex_name():
    return rf"Local\UltronTest-{uuid.uuid4().hex}"  # never the real name: Ultron may be running on this PC


@pytest.mark.skipif(sys.platform != "win32", reason="named mutex is Windows-only")
def test_second_process_is_refused_until_the_first_one_dies(mutex_name):
    from src.services.single_instance import acquire
    child = subprocess.Popen(
        [sys.executable, "-c", "import sys; from src.services.single_instance import acquire; "
         "print(acquire(sys.argv[1]), flush=True); sys.stdin.read()", mutex_name],
        cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "True"
        assert acquire(mutex_name) is False
        assert acquire(mutex_name) is False  # a refused attempt must not take the mutex itself
    finally:
        child.kill()  # a crash, not a clean exit
        child.communicate()
    assert acquire(mutex_name) is True


@pytest.mark.skipif(sys.platform != "win32", reason="named mutex is Windows-only")
def test_mutex_of_an_elevated_instance_counts_as_running(mutex_name):
    import pywintypes
    import win32event
    import win32security
    from src.services.single_instance import acquire
    sd = win32security.SECURITY_DESCRIPTOR()
    sd.SetSecurityDescriptorDacl(1, win32security.ACL(), 0)  # nobody may open it
    sa = pywintypes.SECURITY_ATTRIBUTES()
    sa.SECURITY_DESCRIPTOR = sd
    held = win32event.CreateMutex(sa, False, mutex_name)
    try:
        assert acquire(mutex_name) is False
    finally:
        held.Close()


@pytest.mark.skipif(sys.platform != "win32", reason="named mutex is Windows-only")
def test_mutex_failure_does_not_stop_ultron_from_starting(mutex_name, caplog):
    import win32event
    from src.services.single_instance import acquire
    event = win32event.CreateEvent(None, True, False, mutex_name)  # the name belongs to another kind of object
    try:
        assert acquire(mutex_name) is True
    finally:
        event.Close()
    assert "single-instance" in caplog.text


def test_main_exits_before_touching_shared_state_when_already_running(monkeypatch, caplog):
    import main
    from src.services import single_instance
    monkeypatch.setattr(single_instance, "acquire", lambda: False)
    monkeypatch.setattr(main, "setup_logging", lambda: None)
    for name in ("init_hud_status", "Database", "GlobalHotkey", "start_hud_server", "get_scheduler", "TelegramRemoteListener"):
        monkeypatch.setattr(main, name, lambda *a, _n=name, **k: pytest.fail(f"{_n} used by the second instance"))
    assert main.main() is None
    assert "already running" in caplog.text


# --- M1: atomic .env -----------------------------------------------------------------------

@pytest.fixture
def env(tmp_path, monkeypatch):
    path = tmp_path / "conf" / ".env"
    path.parent.mkdir()
    monkeypatch.setattr(settings, "resolve_env_path", lambda data_dir=None: path)
    monkeypatch.setattr(settings.os, "environ", {k: v for k, v in os.environ.items() if k != "APPROVAL_PIN_HASH"})
    settings.invalidate_config_cache()
    yield path
    settings.invalidate_config_cache()


def test_failed_env_write_keeps_the_old_file(env, monkeypatch):
    env.write_text("AI_API_KEY=keep-me\n", encoding="utf-8")
    real_open = open

    def disk_full(path, mode="r", *a, **k):
        fh = real_open(path, mode, *a, **k)  # "w" has already truncated the target here
        if "w" in mode:
            fh.close()
            raise OSError(28, "No space left on device")
        return fh
    monkeypatch.setattr("builtins.open", disk_full)
    with pytest.raises(OSError):
        settings.update_env_file({"APPROVAL_PIN_HASH": HASH})
    monkeypatch.undo()
    assert env.read_text(encoding="utf-8") == "AI_API_KEY=keep-me\n"
    assert [p.name for p in env.parent.iterdir()] == [".env"]  # no temp copy of the secrets is left behind


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sharing rules")
def test_env_write_waits_for_a_short_reader(env):
    env.write_text("A=1\n", encoding="utf-8")
    fh = open(env, encoding="utf-8")  # another thread or OneDrive reading: os.replace is refused meanwhile
    threading.Timer(0.15, fh.close).start()
    settings.update_env_file({"A": "2"})
    assert env.read_text(encoding="utf-8") == "A=2\n"
    assert [p.name for p in env.parent.iterdir()] == [".env"]


# --- M1: an unreadable .env fails closed ----------------------------------------------------

class Lock:
    """Makes opening ``path`` fail like a file locked by another program, without changing the file."""

    def __init__(self, monkeypatch, path):
        self.on, real_open = True, open

        def guarded(target, *a, **k):
            if self.on and str(target) == str(path):
                raise PermissionError(13, "The process cannot access the file")
            return real_open(target, *a, **k)
        monkeypatch.setattr("builtins.open", guarded)


def _manager():
    ran = []

    def runner(tool, args):
        ran.append(tool)
        return ToolResult(success=True, output={"message": "ran"})
    mgr = ApprovalManager(runner=runner, dispatch=lambda fn: fn(), pin_hash=real_configured_hash)
    return mgr, ran


def _request(mgr, channel="hud"):
    return mgr.create_request("file_delete", {"path": "a.txt"}, channel=channel, summary="delete a.txt")


def test_missing_env_still_means_no_pin(env):
    mgr, ran = _manager()
    rid = _request(mgr)
    assert real_configured_hash() == "" and mgr.pin_required is False
    assert mgr.resolve(rid, True, "hud", mgr.get(rid).args_hash).outcome == APPROVED and ran == ["file_delete"]


def test_locked_env_refuses_approval_then_recovers_by_itself(env, monkeypatch):
    env.write_text(f"APPROVAL_PIN_HASH={HASH}\n", encoding="utf-8")
    lock = Lock(monkeypatch, env)
    mgr, ran = _manager()
    rid = _request(mgr)
    assert mgr.pin_required is True
    assert mgr.resolve(rid, True, "hud", mgr.get(rid).args_hash).outcome == "config_unreadable"
    for _ in range(6):  # more than both the per-request and the global wrong-PIN limits
        assert mgr.verify_pin_and_approve(rid, PIN, "hud").outcome == "config_unreadable"
    assert ran == [] and mgr.get(rid).status == PENDING
    lock.on = False  # same file, same timestamp
    assert mgr.list_pending()[0]["attempts_left"] == 3
    assert mgr.verify_pin_and_approve(rid, PIN, "hud").outcome == APPROVED and ran == ["file_delete"]


def test_undecodable_env_refuses_approval_but_deny_still_works(env):
    env.write_bytes(b"# \xff\xfe not utf-8\n")
    mgr, ran = _manager()
    rid = _request(mgr)
    assert mgr.resolve(rid, True, "hud", mgr.get(rid).args_hash).outcome == "config_unreadable"
    assert mgr.resolve(rid, False, "hud", mgr.get(rid).args_hash).outcome == "denied" and ran == []


def test_pin_known_from_the_environment_does_not_open_an_unreadable_env(env, monkeypatch):
    env.write_bytes(b"\xff\xfe")
    settings.os.environ["APPROVAL_PIN_HASH"] = HASH  # the copy a source run keeps from startup
    mgr, ran = _manager()
    assert mgr.verify_pin_and_approve(_request(mgr), PIN, "hud").outcome == "config_unreadable" and ran == []


def test_trust_window_is_closed_while_env_is_unreadable(env, monkeypatch):
    env.write_text(f"APPROVAL_PIN_HASH={HASH}\n", encoding="utf-8")
    mgr, _ = _manager()
    mgr.grant_trust()
    assert mgr.trust_active("gui_type") is True
    env.write_bytes(b"\xff\xfe")
    assert mgr.trust_active("gui_type") is False


def test_unreadable_env_warns_once_not_on_every_poll(env, caplog):
    env.write_bytes(b"\xff\xfe")
    for _ in range(5):
        settings.get_config_value("AI_MODEL")
    assert sum(r.levelname == "WARNING" and "Could not read" in r.getMessage() for r in caplog.records) == 1


def test_hud_config_recovers_after_a_short_lock(env, monkeypatch):
    env.write_text(f"APPROVAL_PIN_HASH={HASH}\n", encoding="utf-8")
    lock = Lock(monkeypatch, env)
    settings.get_active_config_dict()  # the HUD polls while the file is locked
    lock.on = False
    assert settings.get_active_config_dict()["pin_enabled"] is True


def test_settings_save_never_drops_an_env_it_cannot_stat(env, monkeypatch):
    env.write_text("AI_API_KEY=keep-me\n", encoding="utf-8")
    monkeypatch.setattr(type(env), "exists", lambda self, **k: False)  # what a failing stat looks like
    settings.update_env_file({"A": "1"})
    assert env.read_text(encoding="utf-8") == "AI_API_KEY=keep-me\nA=1\n"


@pytest.fixture
def hud(monkeypatch):
    monkeypatch.setattr(pin_mod, "configured_hash", real_configured_hash)
    monkeypatch.setattr(ui_server, "_HUD_PORT", 5000)
    mgr, ran = _manager()
    monkeypatch.setattr(ui_server, "_APPROVAL_MANAGER", mgr)
    client = ui_server.flask_app.test_client()

    def post(path, **body):
        return client.post(path, base_url=BASE, json=body, headers={"X-HUD-Token": ui_server._HUD_TOKEN})
    return post, mgr, ran


def test_hud_reports_an_unreadable_env_instead_of_a_wrong_pin(env, hud, monkeypatch):
    env.write_bytes(b"\xff\xfe")
    post, mgr, ran = hud
    toasts = []
    monkeypatch.setattr(ui_server, "push_hud_toast", toasts.append, raising=False)
    r = post("/approve", id=_request(mgr), pin=PIN)
    assert (r.status_code, r.get_json()["status"]) == (503, "config_unreadable")
    assert ran == [] and len(toasts) == 1 and PIN not in toasts[0]


def test_pin_gated_settings_are_refused_while_env_is_unreadable(env, hud, monkeypatch):
    from src.services import startup
    env.write_bytes(b"\xff\xfe")
    monkeypatch.setattr(startup, "set_enabled", lambda on: pytest.fail("autostart changed without a PIN check"))
    post, _, _ = hud
    assert post("/settings/startup", enabled=True).status_code == 503
    assert post("/config/pin", action="set", new_pin="2468").status_code == 503


def test_telegram_pin_during_an_unreadable_env_is_consumed_and_can_be_retried(env):
    env.write_bytes(b"\xff\xfe")
    calls = []

    class Api:
        def call(self, method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"message_id": 5}}
    mgr, ran = _manager()
    bridge = tg.TelegramApprovalBridge(mgr, Api(), chat_id="1111", dispatch=lambda fn: fn())
    rid = _request(mgr, "telegram")
    bridge.send_request(mgr.get(rid))
    msg = {"chat": {"id": 1111}, "from": {"id": 1111}, "text": PIN, "message_id": 9}
    assert bridge.handle_message(msg) is True
    assert ("deleteMessage", {"chat_id": "1111", "message_id": 9}) in calls
    assert ".env" in calls[-1][1]["text"] and PIN not in calls[-1][1]["text"]
    assert mgr.get(rid).status == PENDING and ran == []
    env.write_text(f"APPROVAL_PIN_HASH={HASH}\n", encoding="utf-8")
    assert bridge.handle_message(msg) is True and ran == ["file_delete"]


# --- M4: no tool payloads in ultron.log -----------------------------------------------------

@pytest.mark.parametrize("result,status", [
    (ToolResult(success=True, output={"body": "PRIVATE mail text"}), "ok"),
    (ToolResult(success=False, output=None, error="PRIVATE mail text"), "failed"),
])
def test_tool_result_step_logs_only_name_and_status(caplog, result, status):
    import main
    with caplog.at_level("DEBUG"):
        main._log_step(AgentStep("tool_result", f"Tool result: {result.output or result.error}",
                                 tool_name="gmail_read_message", tool_result=result))
    assert f"Step: gmail_read_message {status}" in caplog.text and "PRIVATE" not in caplog.text


# --- L5: Telegram replies are redacted ------------------------------------------------------

@pytest.fixture
def sent(monkeypatch):
    texts = []

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"ok": true, "result": {"message_id": 1}}'

    def urlopen(req, *a, **k):
        texts.append(json.loads(req.data)["text"])
        return Resp()
    monkeypatch.setattr(tg.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(tg, "resolve_credentials", lambda token=None, chat_id=None: (TOKEN, "1"))
    return texts


def test_telegram_reply_is_redacted(sent):
    assert tg.send_telegram_message(f"key {API_KEY} and bot {TOKEN}, مرحبا") is True
    (text,) = sent
    assert API_KEY not in text and TOKEN not in text and "مرحبا" in text


def test_secret_split_over_two_telegram_chunks_is_redacted(sent):
    tg.send_telegram_message("x" * 3990 + " " + API_KEY + " " + "y" * 3000)
    assert len(sent) >= 2 and "a1B2" not in "".join(sent)


def test_requested_wifi_password_is_still_delivered(sent, monkeypatch):
    monkeypatch.setattr(tg, "_schedule_delete", lambda *a: None)
    assert tg.send_ephemeral_secret("password: hunter22") is True  # its own path: shown once, then deleted
    assert sent == ["password: hunter22"]


# --- M5: scheduler.db -----------------------------------------------------------------------

def _asides(path):
    return [p for p in path.parent.iterdir() if p.name.startswith(path.name + ".corrupt-")]


def test_garbage_scheduler_db_is_moved_aside_and_recreated(tmp_path, caplog):
    path = tmp_path / "scheduler.db"
    path.write_bytes(b"definitely not sqlite" * 200)
    svc = SchedulerService(path)
    svc.add("reminder", "stretch", time.time() + 60)
    assert [t["title"] for t in svc.list_pending()] == ["stretch"]
    (aside,) = _asides(path)
    assert aside.read_bytes().startswith(b"definitely not sqlite") and "scheduler.db" in caplog.text


def test_scheduler_db_with_a_damaged_page_is_recovered(tmp_path):
    path = tmp_path / "scheduler.db"
    first = SchedulerService(path)
    for i in range(40):
        first.add("reminder", f"task {i} " + "z" * 180, time.time() + 60)
    with open(path, "r+b") as fh:  # the header and schema stay valid: only an integrity check notices
        fh.seek(4096 * 3)
        fh.write(b"\xff" * 4096)
    svc = SchedulerService(path)
    assert svc.list_pending() == [] and len(_asides(path)) == 1


def test_stale_journal_is_moved_with_the_corrupt_scheduler_db(tmp_path):
    path = tmp_path / "scheduler.db"
    path.write_bytes(b"garbage" * 500)
    (tmp_path / "scheduler.db-journal").write_bytes(b"old journal")
    SchedulerService(path)
    assert not (tmp_path / "scheduler.db-journal").exists()  # SQLite would replay it into the new database


def test_locked_scheduler_db_neither_stops_startup_nor_looks_corrupt(tmp_path, monkeypatch, caplog):
    path = tmp_path / "scheduler.db"
    SchedulerService(path).add("reminder", "keep me", time.time() + 60)
    monkeypatch.setattr(sch, "connect_closing", lambda p: connect_closing(p, timeout=0.05))
    holder = sqlite3.connect(path)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        svc = SchedulerService(path)  # must not raise: main() builds it during startup
    finally:
        holder.rollback()
        holder.close()
    assert _asides(path) == [] and "scheduler.db" in caplog.text
    assert [t["title"] for t in svc.list_pending()] == ["keep me"]


def test_unmovable_corrupt_scheduler_db_does_not_stop_startup(tmp_path, monkeypatch):
    path = tmp_path / "scheduler.db"
    path.write_bytes(b"garbage" * 500)

    def in_use(*a):
        raise PermissionError("in use")
    with monkeypatch.context() as m:
        m.setattr(os, "replace", in_use)
        svc = SchedulerService(path)
        assert path.read_bytes().startswith(b"garbage")
    svc.add("reminder", "later", time.time() + 60)  # recovers on the next use, without a restart
    assert len(svc.list_pending()) == 1 and len(_asides(path)) == 1


# --- M5: JSON state files -------------------------------------------------------------------

USAGE = {"input_tokens": 10, "output_tokens": 5}
STATE_FILES = {
    "habits.json": (lambda: habit_tracker.log_habit("tea"), habit_tracker.get_habits),
    "routines.json": (lambda: routines.save_routine("work", [{"type": "open_app", "app": "notepad"}]), routines.list_routines),
    "recipes.json": (lambda: recipes.save("work", [{"tool": "todo_add", "args": {"task": "a"}}]), recipes.list_recipes),
    "usage_stats.json": (lambda: usage_tracker.record("claude-sonnet-5-5", USAGE), usage_tracker._load),
}


@pytest.mark.parametrize("name", STATE_FILES)
@pytest.mark.parametrize("bad", [b"{cut off", b"\xff\xfe\x00", b'"wrong type"'])
def test_corrupt_state_file_is_kept_aside_when_the_next_save_happens(name, bad):
    save, read = STATE_FILES[name]
    path = runtime_file(name)
    path.write_bytes(bad)
    save()
    assert read()  # works again with the new entry
    (aside,) = _asides(path)
    assert aside.read_bytes() == bad


@pytest.mark.parametrize("name", STATE_FILES)
def test_locked_state_file_is_never_overwritten(name, monkeypatch):
    save, _ = STATE_FILES[name]
    path = runtime_file(name)
    save()
    before = path.read_bytes()
    real = Path.read_text

    def locked(self, *a, **k):
        if self == path:
            raise PermissionError(13, "in use")
        return real(self, *a, **k)
    with monkeypatch.context() as m:
        m.setattr(Path, "read_text", locked)
        try:
            save()
        except OSError:
            pass  # telling the caller is fine; replacing good data with an empty file is not
    assert path.read_bytes() == before and _asides(path) == []


def test_corrupt_reminders_are_kept_aside(tmp_path):
    path = tmp_path / "reminders.json"
    path.write_bytes(b"{cut off")
    svc = ReminderService(path)
    svc.add("call mum", time.time() + 60)
    assert [r.message for r in ReminderService(path).list()] == ["call mum"]
    (aside,) = _asides(path)
    assert aside.read_bytes() == b"{cut off"


def test_reminders_locked_at_startup_survive_the_next_save(tmp_path, monkeypatch):
    path = tmp_path / "reminders.json"
    ReminderService(path).add("old one", time.time() + 60)
    real = Path.read_text

    def locked(self, *a, **k):
        raise PermissionError(13, "in use")
    monkeypatch.setattr(Path, "read_text", locked)
    svc = ReminderService(path)
    svc.add("while locked", time.time() + 70)  # still locked: kept in memory, the file is left alone
    monkeypatch.setattr(Path, "read_text", real)
    assert [r.message for r in ReminderService(path).list()] == ["old one"]
    svc.add("new one", time.time() + 80)
    assert [r.message for r in ReminderService(path).list()] == ["old one", "while locked", "new one"]


def test_reminders_locked_at_startup_still_fire_once_readable(tmp_path, monkeypatch):
    path = tmp_path / "reminders.json"
    ReminderService(path).add("take pills", time.time() - 1)
    real = Path.read_text

    def locked(self, *a, **k):
        raise PermissionError(13, "in use")
    monkeypatch.setattr(Path, "read_text", locked)
    svc = ReminderService(path)
    assert svc.fire_due() == []
    monkeypatch.setattr(Path, "read_text", real)
    assert [r.message for r in svc.fire_due()] == ["take pills"]


# --- Permission switches fail closed ---------------------------------------------------------

ALL_OFF = dict.fromkeys(capabilities.CAPABILITIES, False)
ALL_ON = dict.fromkeys(capabilities.CAPABILITIES, True)


def test_switches_are_off_while_env_is_unreadable_even_with_a_startup_copy(env):
    env.write_bytes(b"\xff\xfe")
    for name in capabilities.CAPABILITIES:
        settings.os.environ[f"ALTRON_ALLOW_{name.upper()}"] = "true"  # what a source run keeps from startup
    assert capabilities.get_all() == ALL_OFF


def test_switches_recover_with_the_saved_values_after_a_lock(env, monkeypatch):
    env.write_text("ALTRON_ALLOW_CAMERA=false\n", encoding="utf-8")
    lock = Lock(monkeypatch, env)
    assert capabilities.get_all() == ALL_OFF
    lock.on = False
    assert capabilities.get_all() == {**ALL_ON, "camera": False}


def test_switches_stay_on_when_there_is_no_env_file(env):
    assert capabilities.get_all() == ALL_ON  # first run: nothing was ever switched off


def test_switches_are_off_in_the_exe_build_too(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "resolve_env_path", real_resolve_env_path)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "app" / "Ultron.exe"))
    monkeypatch.setenv("ALTRON_DATA_DIR", str(tmp_path / "data"))
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / ".env").write_bytes(b"\xff\xfe")
    settings.invalidate_config_cache()
    assert capabilities.get_all() == ALL_OFF


@pytest.mark.parametrize("tool,label", [("file_read", "Files"), ("gui_type", "Keyboard"), ("capture_camera", "Camera")])
def test_tools_are_refused_with_the_real_reason_even_when_approved(env, tool, label):
    env.write_bytes(b"\xff\xfe")
    stub = Tool(name=tool, description="", category=ToolCategory.UTILITY, parameters=[],  # never the real keyboard or camera
                handler=lambda params: pytest.fail(f"{tool} ran"))
    res = stub.run({"path": str(env), "text": "x"}, approved=True)
    assert res.success is False and label in res.error and ".env" in res.error
    assert "switch" not in res.error  # the HUD switch is not the problem


def test_microphone_is_paused_while_env_is_unreadable(env):
    from src.services.voice_service import SpeechRecognitionListener
    listener = SpeechRecognitionListener.__new__(SpeechRecognitionListener)
    listener._user_paused = False
    assert listener.is_paused is False
    env.write_bytes(b"\xff\xfe")
    assert listener.is_paused is True


@pytest.fixture
def camera(monkeypatch):
    import types

    import numpy as np
    released = []

    class Cap:
        def __init__(self, *a):
            pass

        def isOpened(self):
            return True

        def read(self):
            return True, np.zeros((4, 4, 3), np.uint8)

        def release(self):
            released.append(1)
    monkeypatch.setitem(sys.modules, "cv2", types.SimpleNamespace(VideoCapture=Cap, CAP_DSHOW=0))
    svc = CameraService(fps=500, snapshot_interval=0.0)
    svc.released = released
    yield svc
    svc.stop()


def test_camera_does_not_start_while_env_is_unreadable(env, camera):
    env.write_bytes(b"\xff\xfe")
    assert camera.start() is False and ".env" in camera.last_error


def test_running_camera_stops_when_its_switch_reads_off(env, camera):
    assert camera.start() is True and camera.wait_for_frame(2.0)
    env.write_bytes(b"\xff\xfe")
    deadline = time.monotonic() + 3
    while not camera.released and time.monotonic() < deadline:
        time.sleep(0.005)
    assert camera.released and camera.is_running is False and ".env" in camera.last_error


def test_hud_settings_show_why_the_switches_are_off(env, hud):
    client = ui_server.flask_app.test_client()

    def view():
        return client.get("/settings", base_url=BASE, headers={"X-HUD-Token": ui_server._HUD_TOKEN}).get_json()
    assert view()["permissions"] == ALL_ON and view()["permissions_error"] == ""
    env.write_bytes(b"\xff\xfe")
    assert view()["permissions"] == ALL_OFF and ".env" in view()["permissions_error"]
    js = (ROOT / "ui" / "app.js").read_text(encoding="utf-8")
    assert "s.permissions_error" in js  # shown under the switches


@pytest.mark.parametrize("value", [True, False])
def test_switches_cannot_be_saved_while_env_is_unreadable(env, hud, value):
    env.write_bytes(b"\xff\xfe")
    r = hud[0]("/settings/permissions", files=value)
    assert r.status_code == 503 and ".env" in r.get_json()["error"]
    assert env.read_bytes() == b"\xff\xfe"


def test_status_line_reports_the_unreadable_env_first(env):
    assert "env_unreadable" not in [i.code for i in health.check_config("en")]
    env.write_bytes(b"\xff\xfe")
    first = health.check_config("en")[0]  # the HUD and the startup toast show the first error
    assert (first.code, first.severity) == ("env_unreadable", "error")
    assert "الكاميرا" in health.check_config("ar")[0].message


def test_a_split_second_read_failure_switches_nothing_off(env, monkeypatch, caplog):
    env.write_text("A=1\n", encoding="utf-8")
    real_open, left = open, [2]

    def busy(target, *a, **k):
        if str(target) == str(env) and left[0]:
            left[0] -= 1
            raise PermissionError(13, "being replaced")  # os.replace blocks readers for an instant
        return real_open(target, *a, **k)
    monkeypatch.setattr("builtins.open", busy)
    assert capabilities.get_all() == ALL_ON and "Could not read" not in caplog.text


def test_a_lasting_read_failure_is_not_retried_on_every_call(env, monkeypatch):
    env.write_text("A=1\n", encoding="utf-8")
    Lock(monkeypatch, env)
    capabilities.is_enabled("microphone")
    waits = []
    monkeypatch.setattr(settings.time, "sleep", waits.append)
    assert capabilities.is_enabled("microphone") is False and waits == []  # the mic loop asks 33 times a second


# --- Telegram captions ------------------------------------------------------------------------

@pytest.fixture
def captions(monkeypatch):
    seen = []

    class Session:
        def post(self, url, data=None, **k):
            seen.append(data.get("caption"))

            class R:
                @staticmethod
                def json():
                    return {"ok": True}
            return R()
    monkeypatch.setattr(tg, "_session", Session)
    monkeypatch.setattr(tg, "resolve_credentials", lambda token=None, chat_id=None: (TOKEN, "1"))
    return seen


def _png(tmp_path):
    from PIL import Image
    path = tmp_path / "p.png"
    Image.new("RGB", (4, 4)).save(path)
    return str(path)


SENDERS = {
    "document": lambda p, c: tg.send_telegram_document(p, c),
    "file": lambda p, c: tg.send_file(p, c)[0],
    "photo file": lambda p, c: tg.send_telegram_photo(p, c),
    "photo bytes": lambda p, c: tg.send_photo(b"jpeg", c),
}


@pytest.mark.parametrize("kind", SENDERS)
def test_captions_are_redacted(captions, tmp_path, kind):
    assert SENDERS[kind](_png(tmp_path), f"مرحبا key {API_KEY} bot {TOKEN}") is True
    (caption,) = captions
    assert API_KEY not in caption and TOKEN not in caption and "مرحبا" in caption


@pytest.mark.parametrize("kind", SENDERS)
def test_key_cut_by_the_caption_limit_is_redacted(captions, tmp_path, kind):
    SENDERS[kind](_png(tmp_path), "x" * 995 + " " + API_KEY)
    assert "a1B2" not in captions[0] and len(captions[0]) <= 1024


# --- Wi-Fi password: the one deliberate exception ---------------------------------------------

def test_wifi_password_reaches_the_owner_unredacted_and_only_once(sent, monkeypatch):
    password = "token=Abc12345xyz"  # shaped like something redact_secrets removes
    deletions = []
    monkeypatch.setattr(tg, "_schedule_delete", lambda api, chat, msg, delay: deletions.append(delay))
    monkeypatch.setattr(system_tools, "_copy_secret_to_clipboard", lambda text: True)
    monkeypatch.setattr(network_service, "wifi_get_password", lambda ssid: password)
    res = create_default_registry().get("network_control").run({"action": "wifi_get_password", "ssid": "Home"}, approved=True)
    assert res.success and password not in json.dumps(res.output)
    assert len(sent) == 1 and password in sent[0] and deletions == [60]
    tg.send_telegram_message(password)  # every other path still redacts it
    assert password not in sent[1]


# --- Notes: a locked file is never replaced ---------------------------------------------------

@pytest.fixture
def notes_path():
    notes_service.reset_notes_service()
    yield runtime_file("notes.json")
    notes_service.reset_notes_service()


def _lock_reads(monkeypatch, path):
    real = Path.read_text

    def locked(self, *a, **k):
        if self == path:
            raise PermissionError(13, "in use")
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "read_text", locked)


@pytest.mark.parametrize("tool,params", [
    ("note_save", {"title": "new", "content": "x"}), ("todo_add", {"task": "new"}), ("note_list", {}), ("todo_list", {})])
def test_locked_notes_are_reported_and_left_alone(notes_path, monkeypatch, tool, params):
    NotesService(notes_path).note_save("old", "keep me")
    before = notes_path.read_bytes()
    run = create_default_registry().get(tool).run
    with monkeypatch.context() as m:
        _lock_reads(m, notes_path)
        res = run(params)
    assert res.success is False and "cannot be read" in res.error
    assert notes_path.read_bytes() == before and _asides(notes_path) == []
    assert run(params).success is True  # recovers without a restart
    assert NotesService(notes_path).note_read("old")["content"] == "keep me"


def test_corrupt_notes_that_cannot_be_moved_are_not_overwritten(notes_path, monkeypatch):
    notes_path.write_bytes(b"{cut off")

    def in_use(*a):
        raise PermissionError("in use")
    monkeypatch.setattr(os, "replace", in_use)
    with pytest.raises(NotesError):
        NotesService(notes_path)
    assert notes_path.read_bytes() == b"{cut off"


def test_notes_with_damaged_entries_are_kept_aside(notes_path):
    bad = json.dumps({"todos": [{"task": "no id"}], "notes": []}).encode()
    notes_path.write_bytes(bad)
    assert NotesService(notes_path).todo_list() == []
    (aside,) = _asides(notes_path)
    assert aside.read_bytes() == bad


# --- Chat history ------------------------------------------------------------------------------

@pytest.mark.parametrize("bad", [b"{cut off", b"\xff\xfe\x00", b'{"wrong": "type"}'])
def test_corrupt_chat_history_is_kept_aside_before_it_is_replaced(tmp_path, bad):
    path = tmp_path / "conversation_history.json"
    path.write_bytes(bad)
    hist = PersistentHistory(path)
    hist.append("user", "fresh start")
    assert [t["content"] for t in hist.turns()] == ["fresh start"]
    (aside,) = _asides(path)
    assert aside.read_bytes() == bad


def test_locked_chat_history_is_never_overwritten_or_fatal(tmp_path, monkeypatch):
    path = tmp_path / "conversation_history.json"
    hist = PersistentHistory(path)
    hist.append("user", "old turn")
    before = path.read_bytes()
    with monkeypatch.context() as m:
        _lock_reads(m, path)
        assert hist.load_reference() == ""  # AgentExecutor calls this while starting
        hist.append("user", "while locked")
    assert path.read_bytes() == before and _asides(path) == []


def test_forget_also_deletes_the_kept_copies(tmp_path):
    path = tmp_path / "conversation_history.json"
    path.write_bytes(b"{private chat, cut off")
    hist = PersistentHistory(path)
    hist.turns()
    assert len(_asides(path)) == 1
    hist.clear()
    assert _asides(path) == [] and hist.turns() == []
