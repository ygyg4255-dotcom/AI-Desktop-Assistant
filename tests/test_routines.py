"""Workspace routines: storage in a temp runtime dir, every launch mocked."""
import json

import pytest

from src.agent import tools as T
from src.agent.permissions import PermissionGate
from src.services import routines as R


@pytest.fixture(autouse=True)
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("ALTRON_DATA_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def launched(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(T.apps, "handle_app_open",
                        lambda p, approved=False: calls.append(("app", p["app_name"])) or T.apps.ToolResult(success=True, output={}))
    monkeypatch.setattr("src.agent.tools.web.handle_open_url",
                        lambda p: calls.append(("url", p["url"])) or T.apps.ToolResult(success=True, output={}))
    monkeypatch.setattr(T.apps.os, "startfile", lambda p: calls.append(("folder", p)), raising=False)
    monkeypatch.setattr(T.apps.subprocess, "Popen", lambda argv, **k: calls.append(("code", argv)))
    monkeypatch.setattr(T.apps.shutil, "which", lambda n: "C:/code.cmd")
    return calls


@pytest.fixture
def proj(tmp_path_factory):
    return tmp_path_factory.mktemp("proj")


def steps(proj):
    return [{"type": "open_app", "app": "notepad"},
            {"type": "open_folder", "path": str(proj), "in_editor": True},
            {"type": "open_url", "url": "https://github.com"}]


def test_save_list_run_delete_persists(tmp_path, proj, launched):
    r = T.handle_workspace_routine({"action": "save", "name": "Study", "steps": steps(proj)})
    assert r.success
    assert json.loads((tmp_path / "routines.json").read_text(encoding="utf-8"))["Study"][1]["in_editor"] is True
    assert list(T.handle_workspace_routine({"action": "list"}).output["routines"]) == ["Study"]
    out = T.handle_workspace_routine({"action": "run", "name": "study"}).output
    assert len(out["opened"]) == 3 and not out["failed"]
    assert [c[0] for c in launched] == ["app", "code", "url"]
    assert T.handle_workspace_routine({"action": "delete", "name": "Study"}).success
    assert T.handle_workspace_routine({"action": "list"}).output["routines"] == {}
    assert not T.handle_workspace_routine({"action": "run", "name": "Study"}).success


def test_rejects_shell_commands_and_unknown_types(tmp_path):
    for bad in ([{"type": "terminal", "command": "calc"}], [{"type": "open_app"}], [], "x",
                [{"type": "open_url", "url": "https://a.com\nb"}]):
        assert not T.handle_workspace_routine({"action": "save", "name": "x", "steps": bad}).success
    # app names that would need approval (shells, paths) can't be saved either
    for app in ("powershell", "cmd.exe", "C:\\evil.exe", "python -c x"):
        assert not T.handle_workspace_routine(
            {"action": "save", "name": "x", "steps": [{"type": "open_app", "app": app}]}).success


def test_rejects_bad_urls_and_sensitive_folders(tmp_path):
    for url in ("file:///C:/x", "javascript:alert(1)", "ftp://x.com", "https://u:p@x.com"):
        assert not T.handle_workspace_routine(
            {"action": "save", "name": "x", "steps": [{"type": "open_url", "url": url}]}).success
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    assert not T.handle_workspace_routine(
        {"action": "save", "name": "x", "steps": [{"type": "open_folder", "path": str(ssh)}]}).success
    assert not T.handle_workspace_routine(
        {"action": "save", "name": "x", "steps": [{"type": "open_folder", "path": str(tmp_path / "nope")}]}).success


def test_caps_and_bad_names(tmp_path):
    one = [{"type": "open_url", "url": "https://a.com"}]
    assert not T.handle_workspace_routine({"action": "save", "name": "big", "steps": one * (R.MAX_STEPS_PER_ROUTINE + 1)}).success
    for i in range(R.MAX_ROUTINES):
        assert T.handle_workspace_routine({"action": "save", "name": f"r{i}", "steps": one}).success
    assert not T.handle_workspace_routine({"action": "save", "name": "extra", "steps": one}).success
    assert T.handle_workspace_routine({"action": "save", "name": "R0", "steps": one}).success  # overwrite is fine
    assert not T.handle_workspace_routine({"action": "save", "name": "bad/name", "steps": one}).success


def test_run_fails_open_per_step_and_revalidates_disk(tmp_path, launched):
    # tamper with the file: a bad step must be refused at run time, not trusted
    (tmp_path / "routines.json").write_text(json.dumps({"t": [
        {"type": "open_url", "url": "https://ok.com"}]}), encoding="utf-8")
    R.run_steps([{"type": "open_url", "url": "https://ok.com"}], {"open_url": lambda s: "boom"})
    out = R.run_steps(
        [{"type": "open_app", "app": "a"}, {"type": "open_url", "url": "https://ok.com"}],
        {"open_app": lambda s: (_ for _ in ()).throw(RuntimeError("x")), "open_url": lambda s: None})
    assert len(out["failed"]) == 1 and len(out["opened"]) == 1
    (tmp_path / "routines.json").write_text(json.dumps({"t": [{"type": "open_url", "url": "file:///x"}]}), encoding="utf-8")
    out = T.handle_workspace_routine({"action": "run", "name": "t"})
    assert not out.success and launched == []


def test_permission_tier():
    assert "workspace_routine" in PermissionGate.SAFE_TOOLS
