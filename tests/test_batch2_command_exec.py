"""Audit batch 2 (command execution): M-1, M-2, M-3, NV-1, L-6 regression tests."""
import os
import subprocess
from unittest.mock import MagicMock

import pytest

from src.agent import permissions as perm
from src.agent.approvals import ApprovalManager
from src.agent.tools import apps, desktop, files
from src.agent.tools.base import ToolResult
from src.security.pin import hash_pin
from src.services import claude_code_service as ccs

PIN = "7391"


# --- M-1 ---------------------------------------------------------------------------
@pytest.mark.parametrize("cmd", [
    "python -c \"import os; os.remove('a')\"", "robocopy a b /MOV", "Clear-Content x", "Set-Content x 1",
    "'a' | Out-File x", "Copy-Item a b -Force", "reg add HKCU\\x", "schtasks /create", "mklink a b",
    "Set-MpPreference -DisableRealtimeMonitoring 1", "netsh advfirewall set", "taskkill /f /im x",
    "Start-Process calc", "echo hi > out.txt", "& $x", ". $x", "&\"$x\"",
])
def test_m1_risky_terminal_commands_ask(cmd):
    assert perm.needs_approval_terminal_command(cmd)


@pytest.mark.parametrize("cmd", ["dir", "Get-Date", "Get-ChildItem C:\\Users", "ipconfig /all"])
def test_m1_readonly_terminal_commands_run(cmd):
    assert not perm.needs_approval_terminal_command(cmd)


def test_m1_timeout_clamped_and_output_capped(monkeypatch):
    seen = {}

    def fake_run(args, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(args, 0, "x" * 50000, "y" * 50000)

    monkeypatch.setattr(files.subprocess, "run", fake_run)
    res = files.handle_terminal_command({"command": "dir", "timeout": 9999})
    assert seen["timeout"] == 120
    assert len(res.output["stdout"]) == 20000 and len(res.output["stderr"]) == 20000
    files.handle_terminal_command({"command": "dir", "timeout": "junk"})
    assert seen["timeout"] == 60


# --- M-2 ---------------------------------------------------------------------------
@pytest.mark.parametrize("name", ["powershell", "pwsh", "cmd", "cmd.exe", "wt", "mshta", "wscript", "cscript",
                                  "regedit", "mmc", "rundll32", "python", "PowerShell -enc abc"])
def test_m2_shell_apps_ask(name):
    assert perm.needs_approval_app_open(name)


def test_m2_plain_apps_still_open():
    assert not perm.needs_approval_app_open("notepad")


@pytest.mark.parametrize("keys, ask", [(["win", "r"], True), (["windows", "x"], True), (["ctrl", "c"], False)])
def test_m2_hotkey_policy(keys, ask):
    assert perm.needs_approval_gui_hotkey(keys) is ask


def test_m2_hotkey_handler_asks_before_pressing():
    res = desktop.handle_gui_hotkey({"keys": ["win", "r"]})
    assert res.requires_permission and not res.success


def test_m2_gui_type_enter_into_shell_or_command_asks(monkeypatch):
    monkeypatch.setattr(desktop, "_foreground_window_title", lambda: "Run")
    assert desktop.handle_gui_type({"text": "calc", "press_enter": True}).requires_permission
    monkeypatch.setattr(desktop, "_foreground_window_title", lambda: "Notepad")
    assert desktop.handle_gui_type({"text": "del /q x", "press_enter": True}).requires_permission
    assert not perm.needs_approval_gui_type("hello", True, "Notepad", process_name="notepad")
    assert not perm.needs_approval_gui_type("del x", False, "Notepad")  # no Enter: nothing executes


def test_m2_gui_tools_are_conditional_not_safe():
    gate = perm.PermissionGate()
    for t in ("gui_type", "gui_hotkey"):
        assert gate.is_conditional(t) and not gate.is_safe(t)


# --- M-3 ---------------------------------------------------------------------------
@pytest.fixture
def mgr(monkeypatch):
    monkeypatch.setenv("ALTRON_SESSION_TRUST_SECONDS", "180")
    return ApprovalManager(runner=lambda t, a: ToolResult(success=True, output={}), dispatch=lambda fn: fn(),
                           pin_hash=lambda: hash_pin(PIN, iterations=1000))


def _approve(m, tool, args):
    rid = m.create_request(tool, args, channel="hud")
    m.verify_pin_and_approve(rid, PIN, "hud")


def test_m3_trust_bound_to_approved_args(mgr):
    _approve(mgr, "gui_type", {"text": "a"})
    assert mgr.trust_active("gui_type", {"text": "a"})
    assert not mgr.trust_active("gui_type", {"text": "b"})
    assert mgr.trust_active("gui_type", {"text": "a", "_approved": True})  # internal keys ignored


def test_m3_no_trust_for_voice(mgr):
    _approve(mgr, "gui_type", {"text": "a"})
    assert not mgr.trust_active("gui_type", {"text": "a"}, "voice")


@pytest.mark.parametrize("args", [{"path": "C:\\x\\a.exe"}, {"path": "\\\\evil\\s\\a"}, {"app_name": "a.exe"},
                                  {"app_name": "powershell"}])
def test_m3_no_trust_for_app_open_paths_exes_shells(mgr, args):
    _approve(mgr, "app_open", args)
    assert not mgr.trust_active("app_open", args)


# --- NV-1 --------------------------------------------------------------------------
@pytest.mark.parametrize("ch", list('&|<>^%!"'))
def test_nv1_metacharacters_rejected(ch):
    with pytest.raises(ValueError):
        ccs.resolve_project_path(f"proj{ch}calc")


def test_nv1_run_claude_code_refuses_before_launch(monkeypatch):
    monkeypatch.setattr(ccs, "find_claude_binary", lambda: "claude")
    res = ccs.run_claude_code("hi", "a&calc")
    assert not res["ok"] and "metacharacters" in res["output"]
    assert perm.needs_approval_claude_code("a&calc")  # fails closed


def test_nv1_normal_names_ok():
    assert ccs.resolve_project_path("my-project_1").name == "my-project_1"


# --- L-6 ---------------------------------------------------------------------------
@pytest.mark.parametrize("name", ["csrss", "winlogon.exe", "lsass", "explorer", "python", "pythonw.exe", "Altron"])
def test_l6_protected_names_refused(name):
    assert perm.protected_process_reason(name)


def test_l6_explorer_windows_allowed_but_own_pid_refused():
    assert not perm.protected_process_reason("explorer.exe", allow_explorer=True)
    assert perm.protected_process_reason("whatever.exe", os.getpid())
    assert not perm.protected_process_reason("notepad.exe", 4)


def test_l6_explorer_ancestor_window_allowed_but_app_close_blocked(monkeypatch):
    monkeypatch.setattr(perm, "_own_tree_pids", lambda: {1234})
    assert not perm.protected_process_reason("explorer.exe", 1234, allow_explorer=True)
    assert perm.protected_process_reason("explorer.exe", 1234)  # app_close path stays hard-blocked


@pytest.mark.parametrize("browser", ["chrome.exe", "msedge.exe", "brave.exe", "firefox.exe"])
def test_l6_browser_in_own_tree_can_be_closed(monkeypatch, browser):
    monkeypatch.setattr(perm, "_own_tree_pids", lambda: {1234})
    assert not perm.protected_process_reason(browser, 1234)
    assert perm.protected_process_reason("helper.exe", 1234)  # non-browser tree members stay protected


def test_l6_app_close_refuses_without_terminating(monkeypatch):
    import psutil
    victim = MagicMock(pid=999999)
    victim.info = {"pid": 999999, "name": "lsass.exe"}
    monkeypatch.setattr(psutil, "process_iter", lambda attrs=None: [victim])
    res = apps.handle_app_close({"app_name": "lsass"})
    assert not res.success and "protected" in res.error and not res.requires_permission
    victim.terminate.assert_not_called()
    res = apps.handle_app_close({"pid": os.getpid()})
    assert not res.success and not res.requires_permission


def test_l6_window_close_refuses_protected_owner(monkeypatch):
    monkeypatch.setattr(desktop, "_visible_windows", lambda: [(5, "Console")])
    monkeypatch.setattr(desktop, "_protected_window", lambda h: "'python' is a protected process")
    res = desktop.handle_window_close({"title": "Console"})
    assert not res.success and not res.requires_permission


@pytest.mark.parametrize("app", ["steam.exe", "notepad.exe", "whatsapp.exe", "chrome.exe"])
def test_l6_user_app_child_of_altron_can_be_closed(monkeypatch, app):
    # Children are no longer in the protected pid set: user apps launched via app_open are closable.
    monkeypatch.setattr(perm, "_own_tree_pids", lambda: {1234})  # self + terminal ancestor only
    assert not perm.protected_process_reason(app, 5678)


@pytest.mark.parametrize("helper", ["python.exe", "pythonw.exe", "py.exe", "piper.exe", "altron.exe"])
def test_l6_child_helpers_and_self_still_refused(monkeypatch, helper):
    monkeypatch.setattr(perm, "_own_tree_pids", lambda: {1234, os.getpid()})
    assert perm.protected_process_reason(helper, 5678)  # e.g. Dynamic Island child
    assert perm.protected_process_reason("WindowsTerminal.exe", 1234)  # terminal ancestor
    assert perm.protected_process_reason("anything.exe", os.getpid())


# --- ancestor multi-window self-protection ------------------------------------------
def _ancestor_setup(monkeypatch, windows, host=()):
    """Code.exe (pid 1234) is Altron's ancestor and owns `windows` {hwnd: title}."""
    import psutil
    monkeypatch.setattr(perm, "_own_tree_pids", lambda: {1234, os.getpid()})
    monkeypatch.setattr(psutil, "Process", lambda pid: MagicMock(name_=None, **{"name.return_value": "Code.exe"}))
    monkeypatch.setattr(desktop, "_window_pid", lambda h: 1234)
    monkeypatch.setattr(desktop, "_visible_windows", lambda: list(windows.items()))
    monkeypatch.setattr(desktop, "_is_host_window", lambda h, t: h in host)


def test_app_close_still_blocked_on_ancestor_pid(monkeypatch):
    monkeypatch.setattr(perm, "_own_tree_pids", lambda: {1234, os.getpid()})
    assert perm.protected_process_reason("Code.exe", 1234)


def test_window_close_blocked_single_window_ancestor(monkeypatch):
    _ancestor_setup(monkeypatch, {1: "Welcome - Visual Studio Code"})
    assert desktop._protected_window(1)


def test_window_close_blocked_on_altron_own_window(monkeypatch):
    _ancestor_setup(monkeypatch, {1: "a", 2: "b"})
    monkeypatch.setattr(desktop, "_window_pid", lambda h: os.getpid())
    assert desktop._protected_window(1)


def test_window_close_blocked_on_ancestor_host_window(monkeypatch):
    _ancestor_setup(monkeypatch, {1: "AI Desktop Assistant - Visual Studio Code", 2: "Welcome"}, host={1})
    assert desktop._protected_window(1)


def test_window_close_allowed_on_unrelated_sibling(monkeypatch):
    _ancestor_setup(monkeypatch, {1: "AI Desktop Assistant - Visual Studio Code", 2: "Welcome"}, host={1})
    assert not desktop._protected_window(2)
