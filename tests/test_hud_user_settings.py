"""HUD settings: Telegram live-reload, microphone selection + fallback, enforced permissions, Start with Windows."""
import json
import sys
import types

import pytest

import ui_server
from src.agent.tools.base import Tool, ToolCategory, ToolResult
from src.config import capabilities, settings as settings_mod
_real_resolve_env_path = settings_mod.resolve_env_path  # conftest patches the module attribute per test
from src.services import startup, telegram_service, voice_service

BASE = "http://127.0.0.1:5000"
TOKEN = "123456789:" + "A" * 35


@pytest.fixture
def hud(monkeypatch, tmp_path):
    env = tmp_path / ".env"
    env.write_text("AI_MODEL=claude-sonnet-5-5\n", encoding="utf-8")
    monkeypatch.setattr(settings_mod, "resolve_env_path", lambda data_dir=None: env)
    for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "ALTRON_MIC_DEVICE", "TELEGRAM_OWNER_USER_ID",
                *(f"ALTRON_ALLOW_{c.upper()}" for c in capabilities.CAPABILITIES)):
        monkeypatch.setenv(key, "")  # update_env_file writes os.environ; undone on teardown
    settings_mod.invalidate_config_cache()
    monkeypatch.setattr(ui_server, "_HUD_PORT", 5000)
    monkeypatch.setattr(ui_server, "_SETTINGS_HOOKS", {})
    c = ui_server.flask_app.test_client()
    hdr = {"X-HUD-Token": ui_server._HUD_TOKEN}

    class H:
        path = env
        get = staticmethod(lambda p: c.get(p, base_url=BASE, headers=hdr))
        post = staticmethod(lambda p, **b: c.post(p, base_url=BASE, json=b, headers=hdr))
        raw = staticmethod(lambda p, **kw: c.post(p, base_url=BASE, headers=hdr, **kw))
    return H


# ---- auth ----
def test_settings_routes_need_token_and_json(hud):
    c = ui_server.flask_app.test_client()
    assert c.get("/settings", base_url=BASE).status_code == 401
    assert c.post("/settings/permissions", base_url=BASE, json={"camera": False}).status_code == 401
    assert hud.raw("/settings/permissions", data="camera=0",
                   content_type="application/x-www-form-urlencoded").status_code == 415


# ---- Telegram ----
def test_telegram_save_reloads_live_and_never_echoes_token(hud, caplog):
    fired = []
    ui_server.set_settings_hook("telegram", lambda: fired.append(1))
    r = hud.post("/settings/telegram", action="save", bot_token=TOKEN, chat_id="42")
    assert r.status_code == 200 and fired == [1]
    assert TOKEN in hud.path.read_text(encoding="utf-8")
    view = hud.get("/settings")
    assert view.get_json()["telegram"]["token_saved"] is True
    assert TOKEN not in view.get_data(as_text=True) + r.get_data(as_text=True) + caplog.text


def test_telegram_blank_token_keeps_saved_and_validates(hud):
    assert hud.post("/settings/telegram", action="save", bot_token="bad", chat_id="42").status_code == 400
    assert hud.post("/settings/telegram", action="save", bot_token=TOKEN, chat_id="abc").status_code == 400
    hud.post("/settings/telegram", action="save", bot_token=TOKEN, chat_id="42")
    assert hud.post("/settings/telegram", action="save", bot_token="", chat_id="77").status_code == 200
    assert settings_mod.get_config_value("TELEGRAM_BOT_TOKEN") == TOKEN
    assert settings_mod.get_config_value("TELEGRAM_CHAT_ID") == "77"


def test_telegram_disconnect_clears_and_reloads(hud):
    fired = []
    ui_server.set_settings_hook("telegram", lambda: fired.append(1))
    hud.post("/settings/telegram", action="save", bot_token=TOKEN, chat_id="42")
    r = hud.post("/settings/telegram", action="disconnect")
    assert r.status_code == 200 and len(fired) == 2
    assert r.get_json()["telegram"]["token_saved"] is False
    assert TOKEN not in hud.path.read_text(encoding="utf-8")


def test_telegram_test_uses_getme_and_sends_message(hud, monkeypatch, caplog):
    calls = []
    monkeypatch.setattr(telegram_service.TelegramBotApi, "call",
                        lambda self, m, p: calls.append(m) or {"ok": True, "result": {"username": "ultron_bot"}})
    sent = []
    monkeypatch.setattr(telegram_service, "send_telegram_message",
                        lambda text, token=None, chat_id=None: sent.append((token, chat_id)) or True)
    r = hud.post("/settings/telegram", action="test", bot_token=TOKEN, chat_id="42")
    assert r.get_json()["ok"] is True and calls == ["getMe"] and sent == [(TOKEN, "42")]
    assert TOKEN not in r.get_data(as_text=True) + caplog.text


def test_telegram_test_reports_bad_token(hud, monkeypatch):
    monkeypatch.setattr(telegram_service.TelegramBotApi, "call", lambda self, m, p: {"ok": False})
    r = hud.post("/settings/telegram", action="test", bot_token=TOKEN, chat_id="42")
    assert r.get_json()["ok"] is False and TOKEN not in r.get_data(as_text=True)


# ---- Microphone ----
DEVICES = [{"index": 0, "name": "Realtek Microphone", "max_input_channels": 2},
           {"index": 1, "name": "Stereo Mix", "max_input_channels": 2},
           {"index": 2, "name": "USB Headset Mic", "max_input_channels": 1}]


@pytest.fixture
def fake_audio(monkeypatch):
    mod = types.SimpleNamespace(PyAudio=lambda: types.SimpleNamespace(terminate=lambda: None))
    monkeypatch.setitem(sys.modules, "pyaudio", mod)
    monkeypatch.setattr(voice_service, "_pyaudio_input_devices", lambda pa: (DEVICES, 0))


def test_microphone_list_save_and_apply(hud, fake_audio):
    fired = []
    ui_server.set_settings_hook("microphone", lambda: fired.append(1))
    listing = hud.get("/settings/microphones").get_json()
    assert [d["name"] for d in listing["devices"]] == ["Realtek Microphone", "USB Headset Mic"]  # loopback hidden
    assert hud.post("/settings/microphone", device="Nope").status_code == 400
    assert hud.post("/settings/microphone", device="USB Headset Mic").status_code == 200 and fired == [1]
    assert settings_mod.get_config_value("ALTRON_MIC_DEVICE") == "USB Headset Mic"
    assert hud.post("/settings/microphone", device="").status_code == 200  # back to system default
    assert settings_mod.get_config_value("ALTRON_MIC_DEVICE") == ""


def test_unplugged_saved_microphone_falls_back_to_default(hud, fake_audio):
    hud.path.write_text("ALTRON_MIC_DEVICE=Gone Mic\n", encoding="utf-8")
    settings_mod.invalidate_config_cache()
    listing = hud.get("/settings/microphones").get_json()
    assert listing["saved_available"] is False
    from src.services.audio_input import pick_input_device
    assert pick_input_device(DEVICES, "Gone Mic", default_index=0) == 0  # system default, not a crash


# ---- Permissions (enforced at Tool.run) ----
def _tool(name, calls):
    return Tool(name=name, description="", category=ToolCategory.UTILITY, parameters=[],
                handler=lambda p: calls.append(name) or ToolResult(success=True, output="ok"))


@pytest.mark.parametrize("cap,tool", [("files", "file_delete"), ("keyboard", "gui_type"),
                                      ("camera", "capture_camera"), ("files", "code_edit")])
def test_permission_off_blocks_tool_and_on_allows(hud, cap, tool):
    calls = []
    t = _tool(tool, calls)
    assert hud.post("/settings/permissions", **{cap: False}).get_json()["permissions"][cap] is False
    res = t.run({}, approved=True)  # approval cannot override the user's toggle
    assert not res.success and "OFF" in res.error and calls == []
    hud.post("/settings/permissions", **{cap: True})
    assert t.run({}).success and calls == [tool]


def test_unrelated_tool_unaffected_and_bad_payloads_rejected(hud):
    hud.post("/settings/permissions", files=False, keyboard=False, camera=False)
    calls = []
    assert _tool("system_info", calls).run({}).success
    assert hud.post("/settings/permissions", files="no").status_code == 400
    assert hud.post("/settings/permissions", bogus=True).status_code == 400


def test_camera_off_stops_running_camera_and_blocks_start(hud, monkeypatch):
    from src.services import camera_service
    svc = camera_service.get_camera_service()
    stopped = []
    monkeypatch.setattr(svc, "stop", lambda: stopped.append(1))
    hud.post("/settings/permissions", camera=False)
    assert stopped == [1]
    assert svc.start() is False and "OFF" in svc.last_error


def test_microphone_off_pauses_listener(hud):
    listener = voice_service.SpeechRecognitionListener()
    assert listener.is_paused is False
    hud.post("/settings/permissions", microphone=False)
    assert listener.is_paused is True
    hud.post("/settings/permissions", microphone=True)
    assert listener.is_paused is False


# ---- Start with Windows (mocked registry) ----
class FakeWinreg:
    HKEY_CURRENT_USER, KEY_SET_VALUE, REG_SZ = "HKCU", 2, 1

    def __init__(self):
        self.values = {}

    class _Key:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def OpenKey(self, root, path):
        assert (root, path) == ("HKCU", startup.RUN_KEY)
        return self._Key()

    def QueryValueEx(self, key, name):
        if name not in self.values:
            raise FileNotFoundError
        return self.values[name], 1

    def CreateKeyEx(self, root, path, res, access):
        assert (root, path) == ("HKCU", startup.RUN_KEY)
        return self._Key()

    def SetValueEx(self, key, name, r, typ, value):
        self.values[name] = value

    def DeleteValue(self, key, name):
        if name not in self.values:
            raise FileNotFoundError
        del self.values[name]


@pytest.fixture
def reg(monkeypatch):
    fake = FakeWinreg()
    monkeypatch.setitem(sys.modules, "winreg", fake)
    monkeypatch.setattr(sys, "platform", "win32")
    return fake


def test_startup_registry_roundtrip_script_mode(reg, monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert startup.is_enabled() is False
    startup.set_enabled(True)
    cmd = reg.values["Ultron"]
    assert cmd.endswith('main.py"') and startup.is_enabled() is True
    startup.set_enabled(False)
    startup.set_enabled(False)  # idempotent
    assert startup.is_enabled() is False


def test_startup_uses_exe_when_frozen(reg, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\Apps\Ultron\Ultron.exe")
    startup.set_enabled(True)
    assert reg.values["Ultron"] == r'"C:\Apps\Ultron\Ultron.exe"'


def test_startup_route_reads_real_registry_state(hud, reg):
    assert hud.get("/settings").get_json()["startup"] == {"supported": True, "enabled": False}
    assert hud.post("/settings/startup", enabled=True).get_json()["enabled"] is True
    assert "Ultron" in reg.values
    assert hud.post("/settings/startup", enabled="yes").status_code == 400


# ---- frozen .env location ----
def test_frozen_env_defaults_to_runtime_dir_and_creates_it(monkeypatch, tmp_path):
    exe_dir = tmp_path / "Program Files" / "Ultron"
    exe_dir.mkdir(parents=True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_dir / "Ultron.exe"))
    data = tmp_path / "data" / "nested"
    got = _real_resolve_env_path(data)
    assert got == data / ".env" and data.is_dir()


def test_frozen_env_keeps_legacy_exe_env_only_until_data_env_exists(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "Ultron.exe"))
    (tmp_path / ".env").write_text("X=1\n", encoding="utf-8")
    data = tmp_path / "data"
    assert _real_resolve_env_path(data) == tmp_path / ".env"
    data.mkdir()
    (data / ".env").write_text("X=2\n", encoding="utf-8")
    assert _real_resolve_env_path(data) == data / ".env"
