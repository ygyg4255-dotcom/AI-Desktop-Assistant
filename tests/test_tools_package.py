"""src/agent/tools/ package: re-export guard (stale patches must fail loudly) and no import cycles."""
import ast
from pathlib import Path

import pytest

from src.agent import tools

TOOLS_DIR = Path(tools.__file__).parent


@pytest.mark.parametrize("name", ["_run_system_command", "handle_power_control", "_recycle", "ToolResult"])
def test_patching_a_reexport_on_the_package_is_refused(monkeypatch, name):
    # A package-level patch would not reach the submodule that calls it, so the real command would run.
    with pytest.raises(AttributeError, match="Patch the submodule"):
        monkeypatch.setattr(tools, name, lambda *a, **k: None)
    assert getattr(tools, name) is not None


def test_submodule_patch_reaches_the_handler(monkeypatch):
    calls = []
    monkeypatch.setattr(tools.system, "_lock_workstation", lambda: calls.append(1) or True)
    assert tools.handle_power_control({"action": "lock"}).success and calls == [1]


def test_tools_package_never_imports_executor_verifiers_or_the_agent_package():
    for path in TOOLS_DIR.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom):
                mods = [node.module or ""]
                assert not (node.module == "src.agent"), f"{path.name} imports the src.agent package"
            elif isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            else:
                continue
            for m in mods:
                assert m not in ("src.agent.executor", "src.agent.verifiers"), f"{path.name} imports {m}"
