"""ADB phone control: every subprocess call is mocked; no real adb is ever run."""
import subprocess

import pytest

from src.agent import tools as T
from src.agent.approvals import describe_action
from src.agent.permissions import PermissionGate, needs_approval_phone
from src.services import adb_service as A

DEVICES = "List of devices attached\nABC123  device usb:1 model:Pixel\n"


class FakeAdb:
    def __init__(self, devices=DEVICES, battery="", out="ok", code=0):
        self.devices, self.battery, self.out, self.code, self.calls = devices, battery, out, code, []

    def __call__(self, argv, **kw):
        assert kw["shell"] is False and kw["timeout"] >= 30 and isinstance(argv, list)
        self.calls.append(argv[1:])
        if argv[1] == "devices":
            return subprocess.CompletedProcess(argv, 0, self.devices, "")
        if argv[1:3] == ["shell", "dumpsys"]:
            return subprocess.CompletedProcess(argv, 0, self.battery, "")
        return subprocess.CompletedProcess(argv, self.code, self.out, "")


@pytest.fixture
def adb(monkeypatch):
    fake = FakeAdb()
    monkeypatch.setattr(A.shutil, "which", lambda n: "C:/adb.exe")
    monkeypatch.setattr(A, "get_config_value", lambda *k, default="": "")
    monkeypatch.setattr(A.subprocess, "run", fake)
    return fake


def err(params):
    with pytest.raises(A.PhoneError) as e:
        A.run(params)
    return str(e.value)


def test_missing_adb(monkeypatch):
    monkeypatch.setattr(A.shutil, "which", lambda n: None)
    monkeypatch.setattr(A, "get_config_value", lambda *k, default="": "")
    assert "adb was not found" in err({"action": "status"})
    r = T.handle_phone_control({"action": "status"})
    assert not r.success and "adb" in str(r.error or r.output)


def test_no_device_and_unauthorized(adb):
    adb.devices = "List of devices attached\n"
    assert "No phone connected" in err({"action": "battery"})
    adb.devices = "List of devices attached\nABC123  unauthorized usb:1\n"
    assert "unauthorized" in err({"action": "battery"})


def test_status_and_battery(adb):
    out = A.run({"action": "status"})
    assert out["devices"][0]["serial"] == "ABC123" and out["devices"][0]["state"] == "device"
    adb.battery = "Current Battery Service state:\n  AC powered: false\n  USB powered: true\n  status: 2\n  level: 77\n"
    assert A.run({"action": "battery"}) == {"level": 77, "charging": True, "plugged": True}


def test_media_keycodes(adb):
    for key, code in A.MEDIA_KEYS.items():
        A.run({"action": "media", "key": key})
        assert adb.calls[-1] == ["shell", "input", "keyevent", str(code)]
    assert A.MEDIA_KEYS["play_pause"] == 85 and A.MEDIA_KEYS["wake"] == 224
    assert "key must be" in err({"action": "media", "key": "rm -rf /"})


def test_power_commands(adb):
    A.run({"action": "power_off"})
    assert adb.calls[-1] == ["shell", "reboot", "-p"]
    A.run({"action": "reboot"})
    assert adb.calls[-1] == ["reboot"]


@pytest.mark.parametrize("addr", ["", "192.168.1.5", "192.168.1.5:0", "192.168.1.5:70000", "300.1.1.1:5555",
                                  "host.local:5555", "1.2.3.4:5555; calc", "1.2.3.4:5555 && dir", "$(id):5555", "1.2.3:5555"])
def test_connect_rejects_bad_addresses(adb, addr):
    assert "address must be" in err({"action": "connect", "address": addr})
    assert not any(c[0] == "connect" for c in adb.calls)


def test_connect_ok_and_failure(adb):
    adb.out = "connected to 192.168.1.20:5555"
    assert A.run({"action": "connect", "address": "192.168.1.20:5555"})
    assert adb.calls[-1] == ["connect", "192.168.1.20:5555"]
    adb.out = "failed to connect to 192.168.1.20:5555"
    assert "failed" in err({"action": "connect", "address": "192.168.1.20:5555"})


def test_unknown_action_rejected(adb):
    assert "action must be" in err({"action": "shell", "cmd": "ls"})


def test_push_file(adb, tmp_path):
    f = tmp_path / "song.mp3"
    f.write_bytes(b"x")
    A.run({"action": "push_file", "local_path": str(f)})
    assert adb.calls[-1] == ["push", str(f), "/sdcard/Download/song.mp3"]


def test_push_rejects_sensitive_and_bad_paths(adb, tmp_path):
    env = tmp_path / ".env"
    env.write_text("K=1")
    assert "protected" in err({"action": "push_file", "local_path": str(env)})
    assert "protected" in err({"action": "push_file", "local_path": r"\\evil\share\x.txt"})
    ok = tmp_path / "a.txt"
    ok.write_text("a")
    for remote in ("/sdcard/../data/x", "/data/local/tmp/x", "/sdcard/a;rm -rf /", "/sdcard/$(id)"):
        assert "Phone path" in err({"action": "push_file", "local_path": str(ok), "remote_path": remote})
    assert not any(c[0] == "push" for c in adb.calls)


def test_pull_file_rejects_traversal_and_saves_to_downloads(adb, tmp_path, monkeypatch):
    monkeypatch.setattr(A, "get_known_folder", lambda n: tmp_path / "Downloads")
    for remote in ("/sdcard/../etc/passwd", "/sdcard/DCIM/../../x", "/system/build.prop", "", "/sdcard", "/sdcard/x|y"):
        assert err({"action": "pull_file", "remote_path": remote})
    assert not any(c[0] == "pull" for c in adb.calls)
    A.run({"action": "pull_file", "remote_path": "/sdcard/DCIM/pic.jpg"})
    assert adb.calls[-1] == ["pull", "/sdcard/DCIM/pic.jpg", str(tmp_path / "Downloads" / "pic.jpg")]


def test_timeout_is_reported(adb, monkeypatch):
    def boom(*a, **k):
        raise subprocess.TimeoutExpired("adb", 30)
    monkeypatch.setattr(A.subprocess, "run", boom)
    assert "timed out" in err({"action": "status"})


def test_permission_gating(adb, tmp_path):
    assert "phone_control" in PermissionGate.CONDITIONAL_TOOLS
    for a in ("status", "battery", "connect", "media"):
        assert not needs_approval_phone(a)
    for a in ("push_file", "pull_file", "reboot", "power_off", "", "shell"):
        assert needs_approval_phone(a)
    for a in ("push_file", "pull_file", "reboot", "power_off"):
        r = T.handle_phone_control({"action": a, "remote_path": "/sdcard/x"})
        assert r.requires_permission and r.is_dangerous
    assert not any(c[0] in ("reboot", "push", "pull") or c[:2] == ["shell", "reboot"] for c in adb.calls)
    assert T.handle_phone_control({"action": "reboot"}, approved=True).success
    assert adb.calls[-1] == ["reboot"]
    assert describe_action("phone_control", {"action": "power_off"}) == "Power off the phone"
