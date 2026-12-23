"""N-31: reading a secret environment variable from a shell asks (PIN), and its value never leaves the tool."""
import json
import subprocess
import sys
import time
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.agent.approvals import APPROVED, ApprovalManager, describe_action, describe_command, pin_prompt_ar
from src.agent.executor import AgentExecutor
from src.agent.permissions import needs_approval_gui_type, needs_approval_terminal_command
from src.agent.tools.files import _TERMINAL_MAX_CHARS, handle_terminal_command
from src.config.log import redact_secrets
from src.security.pin import hash_pin

PIN = "7391"
HASH = hash_pin(PIN, salt=bytes(range(16)), iterations=1000)  # fixed salt: stable test ids
SALT, DIGEST = HASH.split("$")[2:]
PLAIN = "zz-correct horse-battery-staple"  # no known key shape, and a space in it
MAY_HOLD_KEYS = "read environment variables (may hold keys)"

CMD_READS = [
    "echo %APPROVAL_PIN_HASH%", "echo %approval_pin_hash%", "echo %APPROVAL_PIN_HASH:~0,40%", "echo ^%PIN_HASH^%",
    "echo %GROQ_API_KEY%", "echo %TELEGRAM_BOT_TOKEN%", "echo %CLIENT_SECRET%", "echo %DB_PASSWORD%", "echo %SMTP_PASS%",
    "echo hi & echo %AWS_SECRET_ACCESS_KEY%", "cmd /v:on /c echo !GROQ_API_KEY!",
    "set", "@set", "set APPROVAL", "cmd /c set", "cmd /cset", "for %i in (1) do set", "if 1==1 set", "echo off & set | findstr PIN",
    "env", "env | findstr PIN", "printenv", "printenv APPROVAL_PIN_HASH", "bash -c env", "bash -lc 'echo $APPROVAL_PIN_HASH'",
    "sh -c 'echo ${GROQ_API_KEY}'",
]
POWERSHELL_READS = [
    "$env:APPROVAL_PIN_HASH", "Write-Output $env:GROQ_API_KEY", "${env:DB_PASSWORD}", "Get-ChildItem env:", "gci env:*KEY*", "dir Env:",
    "Get-Content env:APPROVAL_PIN_HASH", "gci Environment::", "(Get-Process -Id $PID).StartInfo.EnvironmentVariables",
    "[Environment]::GetEnvironmentVariable('APPROVAL_PIN_HASH')", "[Environment]::GetEnvironmentVariables()",
    "[Environment]::ExpandEnvironmentVariables('%APPROVAL_' + 'PIN_HASH%')", "Get-ItemProperty HKCU:\\Environment",
]
ORDINARY = [
    "echo %USERPROFILE%", "echo %COMPUTERNAME%", "echo 100% token 50%", "Get-ChildItem | % { $_.Name }", "$token = 5; $token",
    "Select-String -Path a.txt -Pattern API_KEY", "findstr TOKEN notes.txt", "git log --grep password", "dir C:\\proj\\env",
    "Get-ChildItem C:\\proj\\environment", "[Environment]::GetFolderPath('Desktop')", "[System.Environment]::MachineName",
    "conda env list", "Get-Date", "ipconfig /all", "echo the set of env files",
]


@pytest.fixture
def ex():
    return AgentExecutor(ai_client=MagicMock(), database=None)


def _prints(monkeypatch, stdout="", stderr="", code=0):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr))


def _output(monkeypatch, stdout="", stderr="", code=0):
    _prints(monkeypatch, stdout, stderr, code)
    return json.dumps(asdict(handle_terminal_command({"command": "x"}, approved=True)))


# ---- 1. approval ------------------------------------------------------------------------

@pytest.mark.parametrize("shell, command", [("cmd", c) for c in CMD_READS] + [("powershell", c) for c in POWERSHELL_READS])
def test_reading_secret_variables_asks_and_the_prompt_says_so(ex, monkeypatch, shell, command):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("ran without approval"))
    args = {"command": command, "shell": shell}
    assert needs_approval_terminal_command(command)
    assert ex._execute_tool_with_permission("terminal_execute", args).requires_permission
    assert MAY_HOLD_KEYS in describe_command(args, arabic=False)


@pytest.mark.parametrize("command", ORDINARY)
def test_ordinary_commands_do_not_ask(command):
    assert not needs_approval_terminal_command(command)
    assert MAY_HOLD_KEYS not in describe_command({"command": command}, arabic=False)


def test_typing_the_command_into_a_window_asks_too():
    assert needs_approval_gui_type("echo %APPROVAL_PIN_HASH%", True, "Notepad", "notepad")


@pytest.mark.skipif(sys.platform != "win32", reason="cmd.exe")
def test_pin_flow_end_to_end_with_a_real_cmd(ex, monkeypatch):
    monkeypatch.setenv("APPROVAL_PIN_HASH", HASH)
    args = {"command": "echo %APPROVAL_PIN_HASH%", "shell": "cmd"}
    ran = []

    def runner(tool, tool_args):
        ran.append(ex._execute_tool(tool, tool_args, approved=True))
        return ran[-1]

    mgr = ApprovalManager(runner=runner, dispatch=lambda fn: fn(), pin_hash=lambda: HASH)
    rid = mgr.create_request("terminal_execute", args, channel="hud", summary="echo")
    mgr.verify_pin_and_approve(rid, "0000", via="hud")
    assert not ran
    assert mgr.verify_pin_and_approve(rid, PIN, via="hud").outcome == APPROVED
    text = json.dumps(asdict(ran[0]))
    assert ran[0].success and "<redacted" in text
    assert SALT not in text and DIGEST not in text


def test_prompts_are_short_and_hold_no_value():
    prompt = pin_prompt_ar("terminal_execute", {"command": "echo %APPROVAL_PIN_HASH%"})
    assert "قراءة متغيرات النظام" in prompt and "\n" not in prompt and len(prompt) < 120
    for command in (f"set APPROVAL_PIN_HASH={HASH}", "$env:MY_API_TOKEN = 'zz-plain-value'"):
        for text in (describe_action("terminal_execute", {"command": command}), pin_prompt_ar("terminal_execute", {"command": command})):
            assert DIGEST not in text and "zz-plain-value" not in text


def test_a_secret_looking_assignment_cannot_hide_a_risk():
    assert "delete files" in describe_command({"command": "$MY_TOKEN=Remove-Item C:/a.txt"}, arabic=False)


# ---- 2. output --------------------------------------------------------------------------

@pytest.mark.parametrize("layout", [
    "{v}", "FAKE_API_KEY={v}", "OS=Windows_NT\nFAKE_API_KEY={v}\nTEMP=C:\\T",
    "Name                           Value\n----                           -----\nFAKE_API_KEY                   {v}",
    "Name  : FAKE_API_KEY\nValue : {v}", '{{"Name":  "FAKE_API_KEY", "Value":  "{v}"}}',
])
@pytest.mark.parametrize("value", [HASH, PLAIN], ids=["hash", "plain"])
def test_live_values_are_hidden_in_every_layout(monkeypatch, layout, value):
    monkeypatch.setenv("FAKE_API_KEY", value)
    for kind in ({"stdout": layout.format(v=value)}, {"stderr": layout.format(v=value), "code": 1}):
        out = _output(monkeypatch, **kind)
        assert "<redacted" in out
        assert not any(part in out for part in (DIGEST, SALT, "zz-correct", "battery"))


def test_wrapped_and_partial_values_are_hidden(monkeypatch):
    monkeypatch.setenv("APPROVAL_PIN_HASH", HASH)
    wrapped = f"Value : {HASH[:60]}\n        {HASH[60:]}"
    for text in (wrapped, DIGEST, f"{SALT}${DIGEST}", HASH[:50] + "..."):
        out = _output(monkeypatch, text)
        assert "<redacted" in out and DIGEST[-20:] not in out and SALT[:16] not in out


def test_dump_lines_of_variables_ultron_does_not_have_are_hidden(monkeypatch):
    out = _output(monkeypatch, "OTHER_PASSWORD=correct horse battery\nOTHER_API_KEY        zz-cut-by-the-tab...\nPATH=C:\\bin")
    assert "horse" not in out and "zz-cut" not in out and "PATH=C:" in out


def test_a_secret_cut_by_the_output_limit_is_hidden(monkeypatch):
    monkeypatch.setenv("FAKE_API_KEY", PLAIN)
    assert "zz-correct" not in _output(monkeypatch, "." * (_TERMINAL_MAX_CHARS - 12) + PLAIN)


def test_ordinary_output_is_unchanged(monkeypatch):
    monkeypatch.setenv("SHORT_TOKEN", "1")  # too short to search for: it would hit every "1"
    text = f"MAX_TOKENS=4096\n1 file 11 KB\nPATH=C:\\bin\nSHA256  {'ab' * 32}  a.zip"
    _prints(monkeypatch, text)
    assert handle_terminal_command({"command": "x"}, approved=True).output["stdout"] == text


def test_long_runs_do_not_stall_the_redactor_or_the_gate(monkeypatch):
    monkeypatch.setenv("FAKE_API_KEY", PLAIN)
    start = time.perf_counter()
    for text in ("API_KEY_" * 20_000, "TOKEN" * 20_000, "zz-correct" + " " * 50_000):
        redact_secrets(text)
        _output(monkeypatch, text)
    for command in ("%" + "PIN_HASH_" * 2_000, "if " * 5_000, "if" + " " * 5_000 + "x"):
        needs_approval_terminal_command(command)
    assert time.perf_counter() - start < 5  # linear: well under 1 s; quadratic: minutes


@pytest.mark.parametrize("text", [HASH, f"the value is {HASH}.", f"{SALT}${DIGEST}", f"APPROVAL_PIN_HASH={HASH}", f'"APPROVAL_PIN_HASH": "{HASH}"'])
def test_replies_and_logs_never_hold_a_pin_hash(text):
    out = redact_secrets(text)
    assert SALT not in out and DIGEST not in out and redact_secrets(out) == out


@pytest.mark.parametrize("text", [
    "TELEGRAM_BOT_TOKEN=zz-plain", "x DB_PASSWORD=zz-plain y", "CLIENT_SECRET: zz-plain", '{"GROQ_API_KEY": "zz-plain"}', "SMTP_PASS='zz-plain'",
])
def test_replies_and_logs_never_hold_a_named_secret(text):
    assert "zz-plain" not in redact_secrets(text)


@pytest.mark.parametrize("text", [
    "MAX_TOKENS=4096", "input_tokens: 1200", "GROQ_API_KEY: missing", "APPROVAL_PIN_HASH is not set", "bot_token = load()", "ab" * 32,
])
def test_prose_and_code_are_not_redacted(text):
    assert redact_secrets(text) == text
