"""Guards for the secret-handling gates and for the "closing apps never asks" rule."""
from pathlib import Path

import pytest

from src.agent import tools as tools_mod
from src.agent.permissions import PermissionGate, is_sensitive_path

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("tool", ["app_close", "window_close"])
def test_closing_apps_never_asks(tool):
    assert tool in PermissionGate.SAFE_TOOLS
    assert tool not in PermissionGate.DANGEROUS_TOOLS | PermissionGate.CONDITIONAL_TOOLS
    assert not PermissionGate().requires_permission(tool)


@pytest.mark.parametrize("name", ["wifi_vault.json", "wifi_vault.json.corrupt-1700000000", ".wifi_vault-abc.tmp",
                                  ".env", "memory.json", "id_rsa"])
def test_secret_files_are_sensitive(tmp_path, name):
    assert is_sensitive_path(str(tmp_path / name))


def test_file_read_asks_for_the_wifi_vault(tmp_path):
    vault = tmp_path / "wifi_vault.json"
    vault.write_text("{}")
    result = tools_mod.handle_file_read({"path": str(vault)})
    assert result.requires_permission and not result.success


@pytest.mark.parametrize("tool", ["telegram_send_file", "claude_code_run", "file_read"])
def test_data_leaving_or_code_editing_tools_stay_conditional(tool):
    assert tool in PermissionGate.CONDITIONAL_TOOLS
    assert tool not in PermissionGate.SAFE_TOOLS
    assert PermissionGate().refuses_blanket_allow(tool)  # "allow always" cannot defeat the per-call check


def test_build_bundles_the_system_prompt():
    assert "root_dir / 'prompts'" in (ROOT / "build_exe.py").read_text(encoding="utf-8")
