"""Stage 4: HUD status exposes phase/channel, approval prompt, service health; bilingual config diagnostics."""
import json
from unittest.mock import MagicMock

import pytest

import src.agent.executor as executor_mod
import ui_server
from src.agent.approvals import ApprovalManager
from src.agent.executor import AgentExecutor
from src.agent.memory import ConversationMemory
from src.agent.tools import Tool, ToolCategory, ToolResult
from src.config import health
from src.services import hud_status as hs
from src.services import service_health, telegram_service


@pytest.fixture(autouse=True)
def _hud(monkeypatch, tmp_path):
    monkeypatch.setattr(hs, "STATUS_FILE", tmp_path / "status.json")
    hs.init_hud_status()
    monkeypatch.setattr(ui_server, "_APPROVAL_MANAGER", None)
    monkeypatch.setattr(ui_server, "get_services", lambda: {"ai": {"state": "configured"}})


def payload():
    return json.loads(ui_server._get_status_payload_str())


def test_phase_and_channel_reported():
    hs.update_hud_status(state="Thinking", channel="telegram")
    p = payload()
    assert (p["phase"], p["channel"], p["approval"]) == ("thinking", "telegram", {})
    hs.update_hud_status(phase="executing_tool")
    assert payload()["phase"] == "executing_tool"
    hs.update_hud_status(state="Listening", channel="voice")
    assert (payload()["phase"], payload()["channel"]) == ("listening", "voice")


def test_pending_approval_metadata_and_phase_override(monkeypatch):
    monkeypatch.setattr(service_health, "get_config_value", lambda *a, **k: "")
    mgr = ApprovalManager(dispatch=lambda fn: fn())
    monkeypatch.setattr(ui_server, "_APPROVAL_MANAGER", mgr)
    hs.update_hud_status(state="Idle")  # a stale phase must not hide the pending approval
    rid = mgr.create_request("file_delete", {"path": "C:/x.txt"}, channel="voice", summary="Delete x.txt")
    mgr.get(rid).meta["tainted"] = True
    p = payload()
    a = p["approval"]
    assert p["phase"] == "awaiting_approval"
    assert (a["tool"], a["tainted"], a["pin_required"], a["channel"]) == ("file_delete", True, False, "voice")
    assert "x.txt" in a["summary"] and "args" not in a
    mgr.cancel(rid, via="hud")
    assert payload()["phase"] == "idle" and payload()["approval"] == {}


def test_stale_awaiting_phase_without_pending_is_idle():
    hs.update_hud_status(phase="awaiting_approval")
    assert payload()["phase"] == "idle"


def test_payload_includes_services_and_health():
    p = payload()
    assert p["services"]["ai"]["state"] == "configured" and isinstance(p["health"], list)


def test_executor_phases(monkeypatch, tmp_path):
    ex = AgentExecutor(ai_client=MagicMock(), database=None, approvals=ApprovalManager(dispatch=lambda fn: fn()),
                       memory=ConversationMemory(memory_file=tmp_path / "memory.json"))
    seen = []
    ex.registry.register(Tool(name="probe", description="t", category=ToolCategory.UTILITY, parameters=[],
                              handler=lambda p, approved=False: (seen.append(hs.get_hud_status()["phase"]),
                                                                 ToolResult(success=True, output={"message": "ok"}))[1],
                              requires_permission=False))
    ex._execute_tool("probe", {})
    assert seen == ["executing_tool"] and hs.get_hud_status()["phase"] == "thinking"
    ex._origin = "hud"
    ex._turn_tainted = True
    ex._request_approval("file_delete", {"path": "a"}, ToolResult(success=False, output=None, error="x",
                         requires_permission=True, permission_message="Delete a"))
    assert hs.get_hud_status()["phase"] == "awaiting_approval"
    pending = ex._approvals.list_pending()
    assert pending[0]["tainted"] is True
    monkeypatch.setattr(ex, "_process_unlocked", MagicMock(side_effect=RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        ex._process_sync("hi")
    assert hs.get_hud_status()["phase"] == "error"


def test_service_states(monkeypatch):
    cfg = {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1"}
    monkeypatch.setattr(service_health, "get_config_value", lambda *k, **kw: cfg.get(k[0], ""))
    monkeypatch.setattr(service_health, "get_active_provider", lambda: "anthropic")
    monkeypatch.setattr(service_health, "get_provider_config", lambda p: {"api_key": ""})
    cam = MagicMock(is_running=False, last_error="no device")
    monkeypatch.setattr("src.services.camera_service.get_camera_service", lambda: cam)
    monkeypatch.setattr("src.services.gmail_service.status",
                        lambda: {"authorized": True, "needs_reauth": True, "credentials_present": True})
    s = service_health.get_services()
    assert s["ai"]["state"] == "missing_key"
    assert s["camera"] == {"state": "unavailable", "error": "no device"}
    assert s["gmail"]["state"] == "needs_reauth"
    assert s["telegram"]["state"] == "offline"
    cam.is_running = True
    monkeypatch.setattr(telegram_service, "_ACTIVE", MagicMock(_is_running=True, _failures=0))
    s = service_health.get_services()
    assert s["camera"]["state"] == "active" and s["telegram"]["state"] == "polling"
    monkeypatch.setattr(telegram_service, "_ACTIVE", MagicMock(_is_running=True, _failures=2))
    assert service_health.get_services()["telegram"]["state"] == "offline"
    cfg.clear()
    assert service_health.get_services()["telegram"]["state"] == "not_configured"


# --- first-run diagnostics ---------------------------------------------------
@pytest.fixture
def env(monkeypatch, tmp_path):
    vals = {}
    monkeypatch.setattr(health, "get_config_value", lambda *k, **kw: vals.get(k[0], kw.get("default", "")))
    monkeypatch.setattr(health, "get_active_provider", lambda: vals.get("prov", "anthropic"))
    monkeypatch.setattr(health, "get_provider_config",
                        lambda p: {"api_key": vals.get("key", ""), "base_url": vals.get("url", ""), "model": ""})
    monkeypatch.setattr(health, "get_runtime_dir", lambda: tmp_path / "data")
    return vals


def codes(issues):
    return [i.code for i in issues]


def test_missing_key_is_first_and_actionable(env):
    issues = health.check_config("en")
    assert issues[0].code == "ai_key_missing" and issues[0].severity == "error"
    assert "anthropic" in issues[0].message and ".env" in issues[0].message
    assert "telegram_off" in codes(issues) and "gmail_off" in codes(issues)


def test_configured_has_no_errors_and_ollama_needs_no_key(env):
    env.update(key="k", TELEGRAM_BOT_TOKEN="t", TELEGRAM_CHAT_ID="1")
    assert codes(health.check_config("en")) == ["gmail_off"]
    env.update(key="", prov="ollama")
    assert "ai_key_missing" not in codes(health.check_config("en"))


def test_partial_telegram_and_custom_url(env):
    env.update(key="k", prov="custom", TELEGRAM_BOT_TOKEN="t")
    c = codes(health.check_config("en"))
    assert "telegram_partial" in c and "ai_url_missing" in c and "telegram_off" not in c


def test_unwritable_data_dir(env, tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setattr(health, "get_runtime_dir", lambda: blocker / "sub")
    assert "data_dir_unwritable" in codes(health.check_config("en"))


def test_arabic_messages_and_report_format(env):
    ar = health.check_config("ar")
    assert "مفتاح" in ar[0].message and ar[0].message != health.check_config("en")[0].message
    assert health.format_report(ar[:1], "ar").startswith("[خطأ]")
    assert health.format_report(health.check_config("en")[:1], "en").startswith("[ERROR]")


def test_language_resolution(env):
    assert health.lang_from_setting("Arabic") == "ar" and health.lang_from_setting("English") == "en"
    env["ALTRON_LANGUAGE"] = "العربية"
    assert health.check_config()[0].message == health.check_config("ar")[0].message
    assert health.detect_lang("افتح الكاميرا") == "ar" and health.detect_lang("open camera") == "en"


def test_diagnostics_never_contain_secret_values(env):
    env.update(key="sk-ant-SECRET", TELEGRAM_BOT_TOKEN="123:ABC")
    assert "SECRET" not in json.dumps([i.to_dict() for i in health.check_config("en")])
