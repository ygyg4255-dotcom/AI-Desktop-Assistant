"""Phone remote: token gate, LAN isolation, command forwarding, QR payload."""
import pytest

import ui_server

PORT, LAN = 5000, "192.168.1.50"
BASE = f"http://{LAN}:{PORT}"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(ui_server, "_HUD_PORT", PORT)
    monkeypatch.setattr(ui_server, "_REMOTE_ON", True)
    monkeypatch.setattr(ui_server, "_LAN_IP", LAN)
    monkeypatch.setattr(ui_server, "_APPROVAL_MANAGER", None)
    return ui_server.flask_app.test_client()


def lan(client, method, path, token=None, **kw):
    hdr = {"X-Remote-Token": token} if token else {}
    return getattr(client, method)(path, base_url=BASE, headers=hdr, environ_overrides={"REMOTE_ADDR": "192.168.1.77"}, **kw)


@pytest.mark.parametrize("tok", [None, "wrong"])
def test_remote_rejects_bad_token(client, tok):
    assert lan(client, "get", "/remote" + (f"?token={tok}" if tok else "")).status_code == 401
    assert lan(client, "post", "/remote/command", tok, json={"command": "x"}).status_code == 401


def test_remote_valid_token_forwards_command(client, monkeypatch):
    got = []
    monkeypatch.setattr(ui_server, "_COMMAND_HANDLER", got.append)
    assert lan(client, "get", f"/remote?token={ui_server._REMOTE_TOKEN}").status_code == 200
    r = lan(client, "post", "/remote/command", ui_server._REMOTE_TOKEN, json={"command": "hello"})
    assert r.status_code == 200
    import time; time.sleep(0.1)
    assert got == ["hello"]


def test_lan_peer_cannot_reach_hud_api(client):
    r = lan(client, "get", "/status", ui_server._REMOTE_TOKEN)
    assert r.status_code == 403
    assert lan(client, "get", "/index.html").status_code == 403


def test_remote_approve_needs_pin(client):
    r = lan(client, "post", "/remote/approve", ui_server._REMOTE_TOKEN, json={"id": "a", "decision": "approve", "args_hash": "h"})
    assert r.status_code == 403


def test_qr_payload_has_lan_url_and_token(client):
    r = client.get("/remote_qr", base_url=f"http://127.0.0.1:{PORT}", headers={"X-HUD-Token": ui_server._HUD_TOKEN})
    d = r.get_json()
    assert d["url"] == f"http://{LAN}:{PORT}/remote?token={ui_server._REMOTE_TOKEN}"
    assert d["qr"].startswith("data:image/svg+xml")


def test_qr_requires_hud_token(client):
    assert client.get("/remote_qr", base_url=f"http://127.0.0.1:{PORT}").status_code == 401
    assert lan(client, "get", "/remote_qr", ui_server._REMOTE_TOKEN).status_code == 403


def test_remote_status_exposes_only_safe_stats(client, monkeypatch):
    full = {"cpu_percent": 5, "ram_percent": 40, "battery_percent": 90, "battery_plugged": True,
            "net_online": True, "disk_total_gb": 500, "cpu_freq_mhz": 3000}
    monkeypatch.setattr(ui_server, "get_system_metrics", lambda: full)
    r = lan(client, "get", "/remote/status", ui_server._REMOTE_TOKEN)
    assert r.status_code == 200
    assert set(r.get_json()["stats"]) == {"cpu_percent", "ram_percent", "battery_percent", "battery_plugged", "net_online"}
    assert lan(client, "get", "/remote/status").status_code == 401
