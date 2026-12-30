from pathlib import Path

from src.agent.tools import files

ROOT = Path(__file__).resolve().parents[1]


def test_file_read_resolves_path_before_sensitivity_check(monkeypatch):
    seen = []
    target = Path("C:/resolved/secret.txt")
    monkeypatch.setattr(files, "resolve_user_path", lambda p: target)
    monkeypatch.setattr(files, "needs_approval_file_read", lambda p: seen.append(p) or True)
    result = files.handle_file_read({"path": "Desktop/secret.txt"})
    assert result.requires_permission
    assert seen == [str(target)]


def test_build_exe_lists_lazy_imports_and_hud_assets():
    src = (ROOT / "build_exe.py").read_text(encoding="utf-8")
    ocr = [f"winrt.windows.{m}" for m in ("foundation", "foundation.collections", "globalization", "graphics.imaging", "media.ocr", "storage.streams")]
    for name in ("segno", "src.services.remote_access", "webview", "ddgs", "remote.html", "core.js", *ocr):
        assert f'"{name}"' in src


def test_remote_html_moves_token_out_of_url():
    html = (ROOT / "ui" / "remote.html").read_text(encoding="utf-8")
    assert "sessionStorage" in html and "history.replaceState" in html


def test_no_relative_whatsapp_scratch_files():
    src = (ROOT / "src" / "agent" / "tools" / "comms.py").read_text(encoding="utf-8")
    assert 'Path("inspect_' not in src and ".ultron" not in src and "QPdfWriter" not in src
