"""Re-audit 3 low items: R-3 / R-4 (more shells), N-20 (adb in the terminal), N-22 (late-PIN swallow eats
short commands) and N-33 (Start-menu substring match)."""
import subprocess
from unittest.mock import MagicMock

import pytest

from src.agent import permissions as perm
from src.agent import tools
from src.agent.approvals import ApprovalManager
from src.security.pin import hash_pin
from src.services import telegram_service
from src.services.telegram_service import TelegramApprovalBridge


# ---- R-3: app_open of these names is a free command line, so it asks ----
@pytest.mark.parametrize("name", ["git-bash", "Git Bash", "OpenConsole", "ubuntu", "Ubuntu2204", "alacritty", "mintty",
                                  "powershell7", "pwsh-preview", "wezterm", "powershell_ise", "python3"])
def test_r3_shell_names_ask(name):
    assert perm.needs_approval_app_open(name)


@pytest.mark.parametrize("name", ["notepad", "Spotify", "Microsoft Word", "Snipping Tool", "calculator", "7zip",
                                  "Visual Studio Code", "obs-studio"])
def test_r3_plain_apps_still_open(name):
    assert not perm.needs_approval_app_open(name)


# ---- R-4: Enter into these foreground terminals asks ----
@pytest.mark.parametrize("proc", ["ubuntu.exe", "ubuntu2204.exe", "alacritty.exe", "mintty.exe", "powershell_ise.exe",
                                  "wezterm-gui.exe", "OpenConsole.exe", "git-bash.exe"])
def test_r4_shell_processes_ask(proc):
    assert perm.foreground_is_shell("", proc)
    assert perm.needs_approval_gui_type("hello", True, "", proc)
    assert perm.needs_approval_gui_hotkey(["enter"], "", proc)


@pytest.mark.parametrize("title", ["MINGW64:/c/Users/me", "user@pc: ~ - Ubuntu", "Alacritty", "mintty"])
def test_r4_shell_window_titles_ask(title):
    assert perm.needs_approval_gui_type("hello", True, title, "unknownhost")


@pytest.mark.parametrize("proc", ["notepad.exe", "chrome.exe", "winword.exe"])
def test_r4_ordinary_windows_still_type(proc):
    assert not perm.needs_approval_gui_type("hello", True, "Untitled - Notepad", proc)


def test_r4_vscode_asks():
    assert perm.needs_approval_gui_type("ls", True, "main.py - Visual Studio Code", "code.exe")


# ---- N-20: adb through terminal_execute goes through approval, like phone_control ----
@pytest.mark.parametrize("cmd", ["adb pull /sdcard/DCIM/a.jpg .",
                                 "adb shell am start -a android.intent.action.CALL -d tel:123",
                                 "adb shell input text hi", "adb.exe devices", "cmd /c adb shell reboot",
                                 "C:\\platform-tools\\adb.exe shell input tap 1 1"])
def test_n20_adb_in_terminal_asks(cmd):
    assert perm.needs_approval_terminal_command(cmd)


@pytest.mark.parametrize("cmd", ["echo badbeef", "type loadbalancer.txt", "ipconfig"])
def test_n20_adb_inside_other_words_still_runs(cmd):
    assert not perm.needs_approval_terminal_command(cmd)


# ---- N-22: after a PIN prompt, short word commands reach the handler; the PIN is still swallowed ----
PIN = "7391"
HASH = hash_pin(PIN, iterations=1000)
CHAT = OWNER = "1111"


class _Api:
    def __init__(self):
        self.calls = []

    def call(self, method, payload):
        self.calls.append((method, payload))
        return {"ok": True, "result": {"message_id": 42}}


def _msg(text):
    return {"chat": {"id": int(CHAT)}, "from": {"id": int(OWNER)}, "text": text, "message_id": 7}


def _bridge_after_resolved_prompt():
    mgr = ApprovalManager(runner=MagicMock(), dispatch=lambda f: f(), pin_hash=lambda: HASH)
    rid = mgr.create_request("t", {}, channel="telegram")
    api = _Api()
    bridge = TelegramApprovalBridge(mgr, api, CHAT, OWNER, dispatch=lambda f: f())
    bridge.send_request(mgr.get(rid))
    mgr.cancel(rid, "hud")
    return bridge, api


@pytest.mark.parametrize("cmd", ["lock", "mute", "status", "unmute", "battery", "/status"])
def test_n22_short_commands_pass_through_after_pin_prompt(cmd):
    bridge, api = _bridge_after_resolved_prompt()
    assert bridge.handle_message(_msg(cmd)) is False
    assert not any(m == "deleteMessage" for m, _ in api.calls)


@pytest.mark.parametrize("text", [PIN, "7392", "73911"])
def test_n22_late_pin_and_mistyped_numeric_pin_still_swallowed(text):
    bridge, api = _bridge_after_resolved_prompt()
    assert bridge.handle_message(_msg(text)) is True
    assert any(m == "deleteMessage" for m, _ in api.calls)


def test_n22_late_alphanumeric_pin_swallowed_on_exact_match(monkeypatch):
    alpha = "lockpin"
    mgr = ApprovalManager(runner=MagicMock(), dispatch=lambda f: f(), pin_hash=lambda: hash_pin(alpha, iterations=1000))
    rid = mgr.create_request("t", {}, channel="telegram")
    bridge = TelegramApprovalBridge(mgr, _Api(), CHAT, OWNER, dispatch=lambda f: f())
    bridge.send_request(mgr.get(rid))
    mgr.cancel(rid, "hud")
    assert bridge.handle_message(_msg(alpha)) is True
    assert bridge.handle_message(_msg("lock")) is False
    bridge._last_pin_prompt = telegram_service.time.monotonic() - telegram_service.LATE_PIN_WINDOW_S - 1
    assert bridge.handle_message(_msg(PIN)) is False


# ---- N-33: Start-menu lookup matches the exact name or whole words, never a substring, and never a shell ----
_START_APPS = ('[{"Name":"Command Prompt","AppID":"Microsoft.Windows.Shell.RunDialog"},'
               '{"Name":"Developer Command Prompt for VS 2022","AppID":"VS.DevCmd"},'
               '{"Name":"Windows PowerShell","AppID":"PowerShell.App"},'
               '{"Name":"Microsoft Word","AppID":"Microsoft.Office.WINWORD.EXE.15"},'
               '{"Name":"Spotify","AppID":"SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify"}]')


@pytest.fixture
def start_apps(monkeypatch):
    monkeypatch.setattr(tools.apps.shutil, "which", lambda n: "powershell.exe")
    monkeypatch.setattr(tools.apps.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=_START_APPS, stderr=""))


@pytest.mark.parametrize("name", ["mmand", "omman", "ompt", "developer", "Developer Command", "windows", "shell", "ify"])
def test_n33_substring_or_shell_matches_refused(start_apps, name):
    assert tools.apps._lookup_start_app(name) is None


@pytest.mark.parametrize("name,app_id", [("word", "Microsoft.Office.WINWORD.EXE.15"),
                                         ("Microsoft Word", "Microsoft.Office.WINWORD.EXE.15"),
                                         ("spotify", "SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify")])
def test_n33_exact_and_whole_word_matches_resolve(start_apps, name, app_id):
    assert tools.apps._lookup_start_app(name) == app_id
