"""Batch 3 (audit M-4, M-5, M-7): global PIN lockout, no token on bare GET /, /test_config key + SSRF guards."""
import threading
from unittest.mock import MagicMock

import inspect
import pytest

import ui_server
from src.agent import approvals as ap
from src.config import settings as settings_mod
from src.security import pin as pin_mod
from src.services import openai_compat as oc

BASE = "http://127.0.0.1:5000"
PIN = "1234"


@pytest.fixture
def fast_pin(monkeypatch):
    monkeypatch.setattr(pin_mod, "ITERATIONS", 1000)
    return pin_mod.hash_pin(PIN)


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


def _mgr(stored, clock=None):
    return ap.ApprovalManager(runner=lambda n, a: None, pin_hash=lambda: stored, clock=clock or Clock(),
                              dispatch=lambda fn: fn())


# ---- M-4 --------------------------------------------------------------------

def test_lockout_is_global_across_requests(fast_pin):
    clock = Clock()
    m = _mgr(fast_pin, clock)
    # 5 wrong PINs spread over several fresh requests (each would have had 3 fresh guesses before)
    results = []
    for _ in range(ap.PIN_FAIL_LIMIT):
        rid = m.create_request("file_delete", {"path": "x"}, ap.CHANNEL_HUD)
        results.append(m.verify_pin_and_approve(rid, "0000", "hud").outcome)
    assert results[-1] == ap.PIN_LOCKED_OUT
    rid = m.create_request("file_delete", {"path": "y"}, ap.CHANNEL_HUD)
    assert m.verify_pin_and_approve(rid, PIN, "hud").outcome == ap.PIN_LOCKED_OUT  # even the right PIN
    assert m.get(rid).status == ap.PENDING
    clock.t += ap.PIN_LOCKOUT_BASE + 1
    assert m.verify_pin_and_approve(rid, PIN, "hud").outcome == ap.APPROVED


def test_lockout_escalates_and_success_resets(fast_pin):
    clock = Clock()
    m = _mgr(fast_pin, clock)
    for _ in range(ap.PIN_FAIL_LIMIT):
        m.check_pin("0000")
    clock.t += ap.PIN_LOCKOUT_BASE + 1
    for _ in range(ap.PIN_FAIL_LIMIT):
        _, wait = m.check_pin("0000")
    assert wait == ap.PIN_LOCKOUT_BASE * 2
    clock.t += wait + 1
    assert m.check_pin(PIN) == (True, 0.0)
    assert m.check_pin("0000") == (False, 0.0)  # counters reset


def test_config_pin_shares_the_manager_lockout(monkeypatch, fast_pin):
    m = _mgr(fast_pin)
    monkeypatch.setattr(ui_server, "_APPROVAL_MANAGER", m)
    monkeypatch.setattr(ui_server, "_HUD_PORT", 5000)
    monkeypatch.setattr(pin_mod, "configured_hash", lambda: fast_pin)
    monkeypatch.setattr(ui_server, "update_env_file", MagicMock())
    c = ui_server.flask_app.test_client()
    h = {"X-HUD-Token": ui_server._HUD_TOKEN}
    for _ in range(ap.PIN_FAIL_LIMIT):
        c.post("/config/pin", base_url=BASE, headers=h, json={"action": "disable", "current_pin": "0000"})
    r = c.post("/config/pin", base_url=BASE, headers=h, json={"action": "disable", "current_pin": PIN})
    assert r.status_code == 429
    # ... and /approve sees the same lockout
    rid = m.create_request("file_delete", {"path": "x"}, ap.CHANNEL_HUD)
    r = c.post("/approve", base_url=BASE, headers=h, json={"id": rid, "pin": PIN})
    assert r.status_code == 429 and r.get_json()["status"] == ap.PIN_LOCKED_OUT


def test_parallel_wrong_pins_cannot_exceed_limit_and_do_not_block_manager(fast_pin):
    m = _mgr(fast_pin)
    verified = []
    real = pin_mod.verify_pin

    def counting(pin, stored):
        verified.append(pin)
        return real(pin, stored)

    pin_mod.verify_pin = counting
    try:
        threads = [threading.Thread(target=m.check_pin, args=("0000",)) for _ in range(40)]
        [t.start() for t in threads]
        [t.join() for t in threads]
    finally:
        pin_mod.verify_pin = real
    assert len(verified) == ap.PIN_FAIL_LIMIT  # the rest were refused before hashing
    # the manager lock is free while the PIN lock is busy
    with m._pin_lock:
        assert m.create_request("x", {}, ap.CHANNEL_HUD) and m.list_pending()


# ---- M-5 --------------------------------------------------------------------

def test_bare_get_root_does_not_leak_token(monkeypatch):
    monkeypatch.setattr(ui_server, "_HUD_PORT", 5000)
    c = ui_server.flask_app.test_client()
    for path in ("/", "/index.html"):
        body = c.get(path, base_url=BASE).get_data(as_text=True)
        assert ui_server._HUD_TOKEN not in body
    assert c.get("/", base_url="http://evil.example:5000").status_code == 403  # Host allow-list intact
    assert "frame-ancestors 'none'" in c.get("/", base_url=BASE).headers["Content-Security-Policy"]


def test_no_external_browser_launcher():  # the embedded WebView2 popup is the only HUD window
    assert not hasattr(ui_server, "open_hud_window") and not hasattr(ui_server, "webbrowser")
    assert "open_browser" not in inspect.signature(ui_server.start_hud_server).parameters


def test_boot_nonce_is_single_use_and_checked(monkeypatch):
    monkeypatch.setattr(ui_server, "_HUD_PORT", 5000)
    monkeypatch.setattr(ui_server, "_BOOT_NONCE", "nonce-1")
    c = ui_server.flask_app.test_client()
    post = lambda nonce, **kw: c.post("/session", base_url=BASE, json={"nonce": nonce}, **kw)
    assert post("wrong").status_code == 403
    assert c.post("/session", base_url=BASE, data="nonce=nonce-1").status_code == 403  # JSON only
    assert post("nonce-1", headers={"Origin": "http://evil.example"}).status_code == 403
    r = post("nonce-1")
    assert r.status_code == 200 and r.get_json()["token"] == ui_server._HUD_TOKEN
    assert post("nonce-1").status_code == 403  # replay


def test_settings_changes_need_the_pin_when_set(monkeypatch, fast_pin):
    from src.config import capabilities
    monkeypatch.setattr(ui_server, "_APPROVAL_MANAGER", _mgr(fast_pin))
    monkeypatch.setattr(ui_server, "_HUD_PORT", 5000)
    monkeypatch.setattr(pin_mod, "configured_hash", lambda: fast_pin)
    monkeypatch.setattr(ui_server, "update_env_file", MagicMock())
    monkeypatch.setattr(capabilities, "set_enabled", MagicMock())
    monkeypatch.setattr("src.services.startup.set_enabled", MagicMock())
    c = ui_server.flask_app.test_client()
    h = {"X-HUD-Token": ui_server._HUD_TOKEN}
    post = lambda p, **b: c.post(p, base_url=BASE, headers=h, json=b).status_code
    tg = {"action": "save", "bot_token": "123456789:" + "A" * 35, "chat_id": "42"}
    assert post("/settings/telegram", **tg) == 428
    assert post("/settings/telegram", **tg, pin="0000") == 403
    assert post("/settings/telegram", action="disconnect") == 428
    assert post("/settings/permissions", camera=True) == 428
    assert post("/settings/startup", enabled=True) == 428
    assert post("/settings/permissions", camera=False) == 200  # turning OFF is always allowed
    assert post("/settings/startup", enabled=False) == 200
    assert post("/settings/permissions", camera=True, pin=PIN) == 200


def test_app_js_strips_fragment():
    js = (ui_server.UI_DIR / "app.js").read_text(encoding="utf-8")
    assert "location.hash" in js and "history.replaceState" in js


# ---- M-7 --------------------------------------------------------------------

@pytest.fixture
def cfg(monkeypatch):
    monkeypatch.setattr(ui_server, "_HUD_PORT", 5000)
    monkeypatch.setattr(ui_server, "get_provider_config",
                        lambda p: {"model": "m", "api_key": "sk-STORED", "base_url": "https://good.example/v1"})
    seen = {}

    class Fake:
        def __init__(self, provider, base_url, api_key, model, timeout=0):
            seen.update(url=base_url, key=api_key)

        def test_connection(self):
            return True, "ok"

    monkeypatch.setattr(ui_server, "OpenAICompatClient", Fake)
    monkeypatch.setattr(ui_server, "private_target_error", lambda u: None)
    c = ui_server.flask_app.test_client()
    return lambda **b: c.post("/test_config", base_url=BASE, headers={"X-HUD-Token": ui_server._HUD_TOKEN},
                              json={"provider": "custom", "model": "m", **b}), seen


def test_stored_key_not_sent_to_other_host(cfg):
    post, seen = cfg
    r = post(base_url="https://attacker.example/v1", api_key="")
    assert r.status_code == 400 and not seen
    assert post(base_url="https://attacker.example/v1", api_key="sk-typed").status_code == 200
    assert seen["key"] == "sk-typed"


def test_stored_key_used_for_same_base_url(cfg):
    post, seen = cfg
    assert post(base_url="https://good.example/v1/", api_key="").status_code == 200
    assert seen["key"] == "sk-STORED"


@pytest.mark.parametrize("ip", ["10.0.0.5", "169.254.169.254", "192.168.1.1", "172.16.0.1", "fe80::1", "0.0.0.0"])
def test_private_and_link_local_rejected(monkeypatch, ip):
    monkeypatch.setattr(oc.socket, "getaddrinfo", lambda h, p: [(0, 0, 0, "", (ip, 0))])
    assert oc.private_target_error("https://sneaky.example/v1")


def test_public_and_loopback_allowed(monkeypatch):
    monkeypatch.setattr(oc.socket, "getaddrinfo", lambda h, p: [(0, 0, 0, "", ("93.184.216.34", 0))])
    assert oc.private_target_error("https://ok.example/v1") is None
    assert oc.private_target_error("http://127.0.0.1:8080/v1") is None


def test_test_config_rejects_private_target(monkeypatch, cfg):
    post, seen = cfg
    monkeypatch.setattr(ui_server, "private_target_error", oc.private_target_error)
    monkeypatch.setattr(oc.socket, "getaddrinfo", lambda h, p: [(0, 0, 0, "", ("169.254.169.254", 0))])
    assert post(base_url="https://meta.example/v1", api_key="k").status_code == 400 and not seen
