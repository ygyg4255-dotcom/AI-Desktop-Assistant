"""Re-audit report 3 priority-1 fixes: N-30, N-18, N-19, R-2/N-32, N-31."""
import subprocess
from types import SimpleNamespace

import pytest

from src.agent import permissions as perm
from src.agent import tools
from src.services import claude_code_service as svc

NASTY = 'x" & echo pwned> INJECTED.txt & "'


@pytest.mark.parametrize("binary,via_stdin", [("C:/n/claude.cmd", True), ("C:/n/CLAUDE.BAT", True),
                                              ("C:/n/claude.exe", False)])
def test_n30_prompt_never_in_argv_for_cmd_shims(monkeypatch, tmp_path, binary, via_stdin):
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(cmd=cmd, kw=kw)
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(svc, "find_claude_binary", lambda: binary)
    monkeypatch.setattr(svc.subprocess, "run", fake_run)
    monkeypatch.setattr(svc, "build_cli_env", lambda: {})
    assert svc.run_claude_code(NASTY, str(tmp_path))["ok"]
    if via_stdin:
        assert NASTY not in seen["cmd"] and seen["kw"]["input"] == NASTY
    else:
        assert NASTY in seen["cmd"] and seen["kw"]["stdin"] == subprocess.DEVNULL


@pytest.mark.parametrize("dst", [
    "C:\\Py\\Lib\\site-packages\\evil.pth", "C:\\Users\\a\\AppData\\Roaming\\Microsoft\\Windows\\Start Menu\\Programs\\Startup\\a.rdp",
    "C:\\proj\\.git\\hooks\\pre-commit"])
def test_n18_file_copy_asks_for_trigger_destinations(dst):
    assert perm.needs_approval_file_copy("C:\\Users\\a\\Desktop\\a.txt", dst, False)
    assert perm.needs_approval_file_copy(dst, "C:\\Users\\a\\Desktop\\a.txt", False)


def test_n18_plain_copy_still_runs():
    assert not perm.needs_approval_file_copy("C:\\Users\\a\\Desktop\\a.txt", "C:\\Users\\a\\Desktop\\b.txt", False)


@pytest.mark.parametrize("ext", [".scf", ".search-ms", ".appinstaller", ".appx", ".msix", ".msixbundle", ".iso",
                                 ".vhd", ".vhdx", ".diagcab", ".xlsm", ".dotm", ".potm", ".ppam", ".xll", ".chm"])
def test_n19_open_extensions_ask(ext):
    assert perm.needs_approval_file_open("C:\\Users\\a\\Desktop\\f" + ext)


def test_n19_superset_and_documents_still_open():
    assert perm._WRITE_TRIGGER_EXTENSIONS <= perm.RISKY_OPEN_EXTENSIONS
    assert not perm.needs_approval_file_open("C:\\Users\\a\\Desktop\\notes.txt")


def test_n19_handle_file_open_gates_resolved_path(monkeypatch, tmp_path):
    from pathlib import Path
    seen = []
    monkeypatch.setattr(tools.files, "resolve_user_path", lambda v: Path(tmp_path / "resolved.xll"))
    monkeypatch.setattr(tools.files, "needs_approval_file_open", lambda p: seen.append(p) or True)
    res = tools.files.handle_file_open({"path": "desktop/anything"})
    assert res.requires_permission and seen == [str(tmp_path / "resolved.xll")]


QUOTED_ASK = [
    'type "C:\\Users\\John Smith\\AppData\\Local\\Google\\Chrome\\User Data\\Default\\Cookies"',
    'gc "C:\\Users\\John Smith\\AppData\\Roaming\\Opera Software\\Opera Stable\\Login Data"',
    "type 'C:\\Users\\John Smith\\AppData\\Local\\BraveSoftware\\Brave-Browser\\User Data\\Default\\Cookies'",
]


@pytest.mark.parametrize("cmd", QUOTED_ASK)
def test_r2_quoted_sensitive_paths_ask(cmd):
    assert perm.needs_approval_terminal_command(cmd)


def test_r2_quoted_benign_path_runs():
    assert not perm.needs_approval_terminal_command('type "C:\\Users\\John Smith\\Desktop\\my notes.txt"')


@pytest.mark.parametrize("cmd", [
    "$env:TELEGRAM_BOT_TOKEN", "get-childitem env: | out-string", "(gci env:).Value",
    "[Environment]::GetEnvironmentVariables()", "[Environment]::GetEnvironmentVariable('X')",
    "set", "dir; set", "cmd /c set", "echo hi | set"])
def test_n31_env_reads_ask(cmd):
    assert perm.needs_approval_terminal_command(cmd)


@pytest.mark.parametrize("cmd", ["ipconfig", "echo settings", "Get-Date", "dir C:\\offset"])
def test_n31_unrelated_commands_still_run(cmd):
    assert not perm.needs_approval_terminal_command(cmd)


def test_n31_terminal_output_redacted(monkeypatch):
    secret = "sk-ant-" + "a" * 40
    monkeypatch.setattr(tools.files, "needs_approval_terminal_command", lambda c: False)
    monkeypatch.setattr(tools.files.subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=1, stdout=f"KEY={secret}", stderr=f"bad {secret}"))
    res = tools.files.handle_terminal_command({"command": "x"})
    assert secret not in str(res.output) and secret not in str(res.error)
