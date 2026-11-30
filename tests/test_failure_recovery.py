"""Stage 2B: bounded retry of transient read-only failures, no blind retry of mutating tools, honest multi-step state."""
from unittest.mock import MagicMock

import pytest
import src.agent.executor as executor_mod
from src.agent.approvals import ApprovalManager
from src.agent.executor import AgentExecutor
from src.agent.memory import ConversationMemory
from src.agent.tools import Tool, ToolCategory, ToolResult


@pytest.fixture
def ex(monkeypatch, tmp_path):
    monkeypatch.setattr(executor_mod, "update_hud_status", lambda *a, **k: None)
    monkeypatch.setattr(executor_mod.time, "sleep", lambda s: None)
    return AgentExecutor(ai_client=MagicMock(), database=None, approvals=ApprovalManager(dispatch=lambda fn: fn()),
                         memory=ConversationMemory(memory_file=tmp_path / "memory.json"))


def _tool(ex, name, results):
    calls = []
    def handler(p, approved=False):
        calls.append(1)
        return results[min(len(calls), len(results)) - 1]
    ex.registry.register(Tool(name=name, description="t", category=ToolCategory.UTILITY, parameters=[],
                              handler=handler, requires_permission=False))
    return calls


TIMEOUT = ToolResult(success=False, output=None, error="Request timed out")


def test_transient_read_only_failure_recovers_once(ex):
    calls = _tool(ex, "web_fetch", [TIMEOUT, ToolResult(success=True, output={"message": "ok"})])
    assert ex._execute_tool("web_fetch", {}).success and len(calls) == 2


def test_persistent_failure_retries_only_once(ex):
    calls = _tool(ex, "web_fetch", [TIMEOUT])
    assert not ex._execute_tool("web_fetch", {}).success and len(calls) == 2


def test_mutating_tool_not_retried(ex):
    calls = _tool(ex, "file_write", [TIMEOUT])
    assert not ex._execute_tool("file_write", {}).success and len(calls) == 1


def test_multi_step_failure_state_is_reported(ex):
    _tool(ex, "note_save", [ToolResult(success=True, output={"message": "saved"})])
    _tool(ex, "media_control", [ToolResult(success=False, output=None, error="no player")])
    ex._turn_outcomes = []
    ex._execute_tool("note_save", {})
    ex._execute_tool("media_control", {})
    assert ex._turn_outcomes == [("note_save", True), ("media_control", False)]
    ex._append_tool_feedback("media_control", "no player", ToolResult(success=False, output=None, error="no player"))
    last = ex._messages[-1].content
    assert "note_save ok" in last and "media_control FAILED" in last and "never claim a FAILED step" in last
