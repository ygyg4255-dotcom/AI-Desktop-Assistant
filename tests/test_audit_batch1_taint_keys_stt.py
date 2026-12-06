"""Audit batch 1: A-3 terminal reads taint the turn, A-4 Enter / paste into a shell asks, A-7 no cloud STT fallback."""
import inspect

import pytest

from src.agent import executor, permissions as perm
from src.agent.tools import desktop
from src.services import voice_service


# -- A-3 ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("command", ["git log -5", "more README.md", "findstr . x.txt", "Select-String -Path x.txt -Pattern .",
                                     "sls . x.txt", "Get-Content x.txt", "type x.txt", "Get-ChildItem C:\\Users"])
def test_a3_terminal_output_taints(command):
    assert executor._reads_untrusted("terminal_execute", {"command": command}) is True


@pytest.mark.parametrize("command", ["dir", "ipconfig /all", "whoami", "Get-Date", "tasklist", "systeminfo"])
def test_a3_bare_local_queries_stay_exempt(command):
    assert executor._reads_untrusted("terminal_execute", {"command": command}) is False


@pytest.mark.parametrize("command", ["dir C:\\evil", "whoami; git log", "dir | more", ""])
def test_a3_exemption_is_strict(command):
    assert executor._reads_untrusted("terminal_execute", {"command": command}) is True


# -- A-4 ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("keys", [["enter"], ["return"], ["ctrl", "v"]])
def test_a4_submit_keys_ask_in_a_shell(monkeypatch, keys):
    monkeypatch.setattr(perm, "_foreground_process_stem", lambda: "powershell")
    assert perm.needs_approval_gui_hotkey(keys) is True


@pytest.mark.parametrize("keys", [["enter"], ["ctrl", "v"]])
def test_a4_shell_window_title_also_counts(monkeypatch, keys):
    monkeypatch.setattr(perm, "_foreground_process_stem", lambda: "")
    assert perm.needs_approval_gui_hotkey(keys, "Windows PowerShell") is True


@pytest.mark.parametrize("keys", [["enter"], ["ctrl", "v"], ["ctrl", "c"], ["tab"]])
def test_a4_other_windows_and_keys_run(monkeypatch, keys):
    monkeypatch.setattr(perm, "_foreground_process_stem", lambda: "notepad")
    assert perm.needs_approval_gui_hotkey(keys, "Untitled - Notepad") is False
    monkeypatch.setattr(perm, "_foreground_process_stem", lambda: "powershell")
    assert perm.needs_approval_gui_hotkey(["ctrl", "c"]) is False and perm.needs_approval_gui_hotkey(["tab"]) is False


def test_a4_hotkey_handler_asks_and_never_presses(monkeypatch):
    monkeypatch.setattr(perm, "_foreground_process_stem", lambda: "powershell")
    monkeypatch.setattr(desktop, "_foreground_window_title", lambda: "Windows PowerShell")
    monkeypatch.setattr(desktop, "_run_gui", lambda fn: pytest.fail("pressed a key without approval"))
    res = desktop.handle_gui_hotkey({"keys": ["enter"]})
    assert res.requires_permission and not res.success


def test_a4_clipboard_paste_into_shell_asks(monkeypatch):
    monkeypatch.setattr(perm, "_foreground_process_stem", lambda: "powershell")
    monkeypatch.setattr(desktop, "_foreground_window_title", lambda: "Windows PowerShell")
    monkeypatch.setattr(desktop, "_simulate_keybd", lambda *a, **k: pytest.fail("pasted without approval"))
    monkeypatch.setattr(desktop, "_set_clipboard_unicode", lambda t: pytest.fail("touched the clipboard"))
    res = desktop.handle_clipboard_manager({"action": "paste", "text": "shutdown /s\n"})
    assert res.requires_permission and not res.success


def test_a4_clipboard_paste_elsewhere_and_approved_run(monkeypatch):
    pressed = []
    monkeypatch.setattr(perm, "_foreground_process_stem", lambda: "notepad")
    monkeypatch.setattr(desktop, "_foreground_window_title", lambda: "Untitled - Notepad")
    monkeypatch.setattr(desktop, "_simulate_keybd", lambda *a, **k: pressed.append(a))
    monkeypatch.setattr(desktop, "_set_clipboard_unicode", lambda t: True)
    assert desktop.handle_clipboard_manager({"action": "paste", "text": "hi"}).success
    monkeypatch.setattr(perm, "_foreground_process_stem", lambda: "powershell")
    monkeypatch.setattr(desktop, "_foreground_window_title", lambda: "Windows PowerShell")
    assert desktop.handle_clipboard_manager({"action": "paste", "text": "hi"}, approved=True).success
    assert len(pressed) == 2


def test_a4_clipboard_is_conditional_not_safe():
    assert "clipboard_manager" in perm.PermissionGate.CONDITIONAL_TOOLS
    assert "clipboard_manager" not in perm.PermissionGate.SAFE_TOOLS


# -- A-7 ----------------------------------------------------------------------------------------
def test_a7_voice_service_has_no_cloud_stt_fallback():
    src = inspect.getsource(voice_service)
    assert "recognize_google" not in src and "speech_recognition" not in src
    assert not hasattr(voice_service.SpeechRecognitionListener, "_run_legacy_fallback")


def test_a7_empty_transcript_makes_no_network_call(monkeypatch):
    """An empty local transcript is dropped: importing speech_recognition (the only Google path) would blow up here."""
    import builtins
    real_import = builtins.__import__

    def guarded(name, *a, **k):
        if name.split(".")[0] == "speech_recognition":
            pytest.fail("speech_recognition imported: cloud STT path is back")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", guarded)
    listener = voice_service.SpeechRecognitionListener.__new__(voice_service.SpeechRecognitionListener)
    listener._whisper_model = None
    listener._groq = type("NoGroq", (), {"transcribe": staticmethod(lambda pcm: None)})()
    assert listener._transcribe(b"\x00\x00" * 160, None) == ""
