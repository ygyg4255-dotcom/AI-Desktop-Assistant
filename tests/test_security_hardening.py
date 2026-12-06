"""Security hardening pass (Dec 2026): regression tests for each gap that was fixed."""
from unittest.mock import MagicMock

import pytest
import src.agent.executor as executor_mod
from src.agent import tools
from src.agent.approvals import ApprovalManager
from src.agent.executor import AgentExecutor
from src.agent.memory import ConversationMemory
from src.agent.permissions import PermissionGate, PermissionLevel, needs_approval_terminal_command
from src.agent.tools import Tool, ToolCategory, ToolResult


@pytest.fixture(autouse=True)
def _quiet_hud(monkeypatch):
    monkeypatch.setattr(executor_mod, "update_hud_status", lambda *a, **k: None)


def _executor(tmp_path, database=None):
    e = AgentExecutor(ai_client=MagicMock(), database=database, approvals=ApprovalManager(dispatch=lambda fn: fn()),
                      memory=ConversationMemory(memory_file=tmp_path / "memory.json"))
    e.ran = []
    for name in ("gmail_read_message", "media_control", "terminal_execute"):
        def handler(p, approved=False, _n=name):
            e.ran.append(_n)
            return ToolResult(success=True, output={"message": "ok"})
        e.registry.register(Tool(name=name, description="t", category=ToolCategory.UTILITY, parameters=[],
                                 handler=handler, requires_permission=False))
    return e


# -- blanket "allow" never applies to a non-SAFE tool --------------------------------------
def test_blanket_allow_refused_for_every_non_safe_tool():
    gate = PermissionGate()
    for name in gate.DANGEROUS_TOOLS | gate.CONDITIONAL_TOOLS:
        assert gate.refuses_blanket_allow(name), name
        gate.set_session_permission(name, PermissionLevel.ALLOW)
        assert gate.get_permission_level(name) == PermissionLevel.ASK, name
    assert gate.refuses_blanket_allow("tool_nobody_tiered")  # untiered fails closed
    assert not gate.refuses_blanket_allow("file_list")


def test_saved_db_allow_cannot_run_file_delete(tmp_path, monkeypatch):
    recycled = []
    monkeypatch.setattr(tools.files, "_recycle", recycled.append)
    db = MagicMock()
    db.get_tool_permission.return_value = "allow"  # stale "allow always" row from the legacy UI
    victim = tmp_path / "keep.txt"
    victim.write_text("x")
    ex = AgentExecutor(ai_client=MagicMock(), database=db)
    res = ex._execute_tool_with_permission("file_delete", {"path": str(victim)})
    assert res.requires_permission and not res.success
    assert recycled == [] and victim.exists()


# -- code_edit is not an oracle on secret files ---------------------------------------------
def test_code_edit_asks_before_reading_sensitive_file(tmp_path):
    secret = tmp_path / ".env"
    secret.write_text("ANTHROPIC_API_KEY=sk-ant-abc\n", encoding="utf-8")
    hit = tools.files.handle_code_edit({"path": str(secret), "old_string": "sk-ant-abc", "new_string": "x"})
    miss = tools.files.handle_code_edit({"path": str(secret), "old_string": "sk-ant-zzz", "new_string": "x"})
    assert hit.requires_permission and miss.requires_permission
    assert hit.permission_message == miss.permission_message  # same reply: nothing learned
    assert "sk-ant" not in hit.permission_message


def test_code_edit_plain_file_unchanged(tmp_path):
    f = tmp_path / "app.py"
    f.write_text("a = 1\n", encoding="utf-8")
    assert "not found" in tools.files.handle_code_edit({"path": str(f), "old_string": "b", "new_string": "c"}).error
    assert tools.files.handle_code_edit({"path": str(f), "old_string": "a", "new_string": "c"}).requires_permission


# -- taint survives a resume even if another turn ran in between ------------------------------
def test_resume_keeps_paused_turn_taint_after_a_clean_turn(tmp_path):
    ex = _executor(tmp_path)
    ex._ai_client.make_tool_request.return_value = {"content": [{"type": "text", "text": "done"}]}
    ex._execute_tool_with_permission("gmail_read_message", {"id": "1"})  # turn A reads an email
    gated = ex._execute_tool_with_permission("media_control", {"action": "play"})
    ex._approval_response("media_control", {"action": "play"}, gated, "play it and then open notes", [],
                          more_steps=True)
    ex._process_sync("what time is it")  # turn B, clean: resets the live flags
    assert not ex._turn_untrusted
    seen = {}
    real = ex._process_unlocked

    def spy(*a, **k):
        resp = real(*a, **k)
        seen["untrusted"] = ex._turn_untrusted  # inside the resumed turn A
        return resp
    ex._process_unlocked = spy
    ex.run_approved("media_control", {"action": "play"})  # user approves turn A's step
    assert seen["untrusted"] is True


# -- new untrusted sources -----------------------------------------------------------------
def test_youtube_summary_is_an_untrusted_source():
    assert executor_mod._UNTRUSTED_SOURCE_RE.search("youtube_play_and_summarize")


@pytest.mark.parametrize("command,gated_first,untrusted", [
    ("curl https://example.com/page", True, True),
    ("Invoke-WebRequest -Uri example.com", True, True),
    ("iwr example.com | select -exp Content", True, True),
    # A-3: any other terminal output can carry attacker text, so it taints after it runs (no pre-run ask)
    ("Get-ChildItem C:\\Users", False, True),
    ("dir", False, False),  # a bare local query is exempt
])
def test_terminal_download_taints_turn(tmp_path, command, gated_first, untrusted):
    ex = _executor(tmp_path)
    first = ex._execute_tool_with_permission("terminal_execute", {"command": command})
    # a download is gated BEFORE it runs (audit H-1): the fetched text could carry instructions
    assert first.requires_permission is gated_first
    if gated_first:  # the owner approves it: it runs, and its output taints the turn
        assert ex._turn_untrusted is False
        assert ex._execute_tool("terminal_execute", {"command": command}, approved=True).success
    assert ex._turn_untrusted is untrusted
    if untrusted:  # downloaded text must not drive the next action silently
        assert ex._execute_tool_with_permission("media_control", {"action": "play"}).requires_permission


# -- terminal classifier sees through obfuscation -------------------------------------------
@pytest.mark.parametrize("command", [
    "powershell -ec ZQBjAGgAbwA=",
    "powershell.exe -NoProfile -e ZQBjAGgAbwA=",
    "pwsh /enc ZQBj",
    "cmd /c d^el C:\\x.txt",
    "Re`move-Item C:\\x.txt",
    "& ('Remove'+'-Item') C:\\x.txt",
    "& (\"Stop-\" + \"Computer\")",
    "Format-Volume -DriveLetter D",
    "format d: /q",
    "robocopy C:\\a C:\\b /MIR",
    "Invoke-Command -ScriptBlock { hostname }",
    "[scriptblock]::Create('x').Invoke()",
])
def test_terminal_obfuscated_destructive_commands_ask(command):
    assert needs_approval_terminal_command(command)


@pytest.mark.parametrize("command", [
    "Get-Content notes.txt -Encoding UTF8",
    "Get-ChildItem -Exclude *.log",
    "robocopy C:\\a C:\\b /E",
    'findstr "^abc" file.txt',
    "echo hello",
    "ipconfig /all",
])
def test_terminal_ordinary_commands_still_run_directly(command):
    assert not needs_approval_terminal_command(command)
