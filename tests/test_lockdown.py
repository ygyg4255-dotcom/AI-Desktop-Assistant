"""Lockdown mode: everything mocked (no real lock, camera, network or input polling)."""
import threading

import pytest

from src.agent.permissions import PermissionGate, needs_approval_lockdown
from src.services import lockdown_service as ls


@pytest.fixture
def env(monkeypatch):
    log = {"lock": 0, "photo": [], "text": [], "capture": 0}
    state = {"tick": 100, "photo": "snap.jpg"}
    monkeypatch.setattr(ls, "_lock_workstation", lambda: log.__setitem__("lock", log["lock"] + 1) or True)
    monkeypatch.setattr(ls, "_last_input_tick", lambda: state["tick"])

    def cap():
        log["capture"] += 1
        return state["photo"]
    monkeypatch.setattr(ls, "_capture_photo", cap)
    monkeypatch.setattr(ls, "_send_photo", lambda p, c: log["photo"].append((p, c)) or True)
    monkeypatch.setattr(ls, "_send_text", lambda t: log["text"].append(t) or True)
    return log, state


def make(clock=None, **kw):
    kw.setdefault("cooldown", 20.0)
    return ls.LockdownService(clock=clock or (lambda: 0.0), **kw)


def test_arm_locks_and_disarm_stops_thread(env):
    log, _ = env
    svc = make(grace=60, poll=0.01)
    status = svc.arm()
    assert log["lock"] == 1 and status["active"] and status["locked"]
    thread = svc._thread
    assert svc.disarm()["active"] is False
    assert not thread.is_alive() and not svc.status()["active"]


def test_input_during_grace_is_ignored(env):
    log, state = env
    svc = make(grace=0.3, poll=0.01)
    svc.arm()
    state["tick"] = 999  # input while still inside the grace window
    svc.disarm()
    assert log["photo"] == [] and log["text"] == []


def test_input_after_grace_sends_photo_with_cooldown(env):
    log, state = env
    now = [0.0]
    svc = make(clock=lambda: now[0])
    spoken = []
    svc.speak = spoken.append
    svc._on_input()
    assert log["photo"] and log["photo"][0][0] == "snap.jpg" and "input detected" in log["photo"][0][1]
    assert spoken and svc.alerts_sent == 1
    now[0] = 5.0
    svc._on_input()  # inside the cooldown
    assert len(log["photo"]) == 1
    now[0] = 25.0
    svc._on_input()
    assert len(log["photo"]) == 2


def test_monitor_thread_detects_input_after_grace(env, monkeypatch):
    log, state = env
    sent = threading.Event()
    monkeypatch.setattr(ls, "_send_photo", lambda p, c: (log["photo"].append((p, c)), sent.set(), True)[2])
    svc = make(grace=0.05, poll=0.01)
    try:
        svc.arm()
        threading.Event().wait(0.2)  # grace over, baseline taken
        state["tick"] = 5000
        assert sent.wait(2)
    finally:
        svc.disarm()


def test_camera_failure_falls_back_to_text(env):
    log, state = env
    state["photo"] = None
    svc = make()
    svc._on_input()
    assert log["photo"] == [] and len(log["text"]) == 1 and "no camera snapshot" in log["text"][0]


def test_speech_failure_does_not_raise(env):
    svc = make()
    svc.speak = lambda t: (_ for _ in ()).throw(RuntimeError("tts down"))
    svc._on_input()


def test_permission_gate_disarm_asks():
    assert "lockdown_mode" in PermissionGate.CONDITIONAL_TOOLS
    assert not needs_approval_lockdown("arm") and not needs_approval_lockdown("status")
    assert needs_approval_lockdown("disarm") and needs_approval_lockdown("")


def test_tool_handler_gates_disarm(env, monkeypatch):
    from src.agent import tools as T
    svc = make(grace=60, poll=0.01)
    monkeypatch.setattr(T.system, "get_lockdown_service", lambda: svc)
    assert T.handle_lockdown_mode({"action": "arm"}).success
    r = T.handle_lockdown_mode({"action": "disarm"})
    assert r.requires_permission and svc.status()["active"]
    assert T.handle_lockdown_mode({"action": "disarm"}, approved=True).success
    assert not svc.status()["active"]
