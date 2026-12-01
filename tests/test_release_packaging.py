"""Release 1.0.0 packaging: version consistency, no secrets in the build, required assets bundled.

Static checks always run. Build-output checks run only after ``python build_exe.py`` (CI has no dist/
folder, so they skip there). Nothing here runs PyInstaller or touches the network."""
import re
from pathlib import Path

import pytest

from src.config.settings import Settings
from src.config.version import __version__

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist" / "AIDesktopAssistant"

# Personal or secret files that must never be copied into a build.
SECRET_NAMES = {"credentials.json", "token.json", "gmail_credentials.json", "gmail_token.json",
                "memory.json", "status.json", "telegram_offset.json", "telegram_ephemeral.json",
                "conversation_history.json", "wifi_vault.json"}
SECRET_PREFIXES = ("altron.log", "wifi_vault")
SECRET_SUFFIXES = (".db", ".db-journal", ".db-wal", ".db-shm", ".sqlite", ".sqlite3")
# Anthropic, OpenAI-style and Telegram bot token shapes.
KEY_SHAPE = re.compile(rb"sk-ant-[A-Za-z0-9_-]{20,}|sk-(?:proj-)?[A-Za-z0-9_-]{32,}|\b\d{8,10}:[A-Za-z0-9_-]{35}\b")

built = pytest.mark.skipif(not DIST.is_dir(), reason="no PyInstaller build in dist/ (run: python build_exe.py)")


def _build_files():
    return [p for p in DIST.rglob("*") if p.is_file()]


def test_version_is_1_0_0_everywhere_it_is_defined():
    assert __version__ == "1.0.0"
    assert Settings.__dataclass_fields__["app_version"].default == __version__
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert re.search(rf"^## \[{re.escape(__version__)}\]", changelog, re.M)


def test_gitignore_keeps_build_outputs_and_secrets_out_of_git():
    lines = {line.strip() for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()}
    for pattern in (".env", "dist/", "build/", "*.db", "*.log", "data/gmail_credentials.json",
                    "data/gmail_token.json"):
        assert pattern in lines, pattern


def test_source_assets_the_bundle_needs_exist():
    for rel in ("main.py", "ui/index.html", "ui/app.js", "ui/style.css", "prompts/system_prompt.txt",
                ".env.example"):
        assert (ROOT / rel).is_file(), rel


@built
def test_built_version_matches_the_source_version():
    assert (DIST / "VERSION").read_text(encoding="utf-8").strip() == __version__
    assert (DIST / "AIDesktopAssistant.exe").is_file()


@built
def test_no_secret_or_personal_files_in_the_build():
    leaked = []
    for path in _build_files():
        name = path.name.lower()
        if name == ".env.example":  # the blank template is shipped on purpose
            continue
        if (name == ".env" or name.startswith(".env.") or name in SECRET_NAMES
                or name.startswith(SECRET_PREFIXES) or name.endswith(SECRET_SUFFIXES)):
            leaked.append(str(path.relative_to(DIST)))
    assert not leaked


@built
def test_no_key_shaped_strings_in_the_build():
    hits = [str(p.relative_to(DIST)) for p in _build_files()
            if p.stat().st_size <= 50 * 1024 * 1024 and KEY_SHAPE.search(p.read_bytes())]
    assert not hits


@built
def test_required_ui_and_prompt_assets_are_bundled():
    files = _build_files()

    def has(name, parent):
        return any(p.name == name and p.parent.name == parent for p in files)

    for name in ("index.html", "app.js", "style.css"):
        assert has(name, "ui"), name
    assert has("system_prompt.txt", "prompts")


@built
def test_hud_assets_are_at_the_path_ui_server_serves_from():
    # Frozen ui_server resolves UI_DIR as <sys._MEIPASS>/ui, i.e. dist/<app>/_internal/ui.
    for name in ("index.html", "app.js", "core.js", "style.css"):
        assert (DIST / "_internal" / "ui" / name).is_file(), name


@built
def test_piper_espeak_data_is_bundled():
    # Missing phontab makes espeak abort the process at TTS preload.
    assert (DIST / "_internal" / "piper" / "espeak-ng-data" / "phontab").is_file()


def test_ui_server_serves_from_meipass_when_frozen(monkeypatch, tmp_path):
    import importlib
    import sys
    import ui_server
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    try:
        assert importlib.reload(ui_server).UI_DIR == tmp_path / "ui"
    finally:
        monkeypatch.delattr(sys, "_MEIPASS", raising=False)
        importlib.reload(ui_server)
