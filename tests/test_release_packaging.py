"""Release 1.0.0 packaging: version consistency, no secrets in the build, required assets bundled.

Static checks always run. Build-output checks run only after ``python build_exe.py`` (CI has no dist/
folder, so they skip there). Nothing here runs PyInstaller or touches the network."""
import re
from pathlib import Path

import pytest

from src.config.settings import Settings
from src.config.version import __version__

ROOT = Path(__file__).resolve().parents[1]

# Personal or secret files that must never be copied into a build.
SECRET_NAMES = {"credentials.json", "token.json", "gmail_credentials.json", "gmail_token.json",
                "memory.json", "status.json", "telegram_offset.json", "telegram_ephemeral.json",
                "conversation_history.json", "wifi_vault.json"}
SECRET_PREFIXES = ("altron.log", "wifi_vault")
SECRET_SUFFIXES = (".db", ".db-journal", ".db-wal", ".db-shm", ".sqlite", ".sqlite3")
# Anthropic, OpenAI-style and Telegram bot token shapes.
KEY_SHAPE = re.compile(rb"sk-ant-[A-Za-z0-9_-]{20,}|sk-(?:proj-)?[A-Za-z0-9_-]{32,}|\b\d{8,10}:[A-Za-z0-9_-]{35}\b")

EXE = ROOT / "dist" / "Ultron.exe"  # `python build_exe.py --onefile`
built = pytest.mark.skipif(not EXE.is_file(), reason="no onefile build in dist/ (run: python build_exe.py --onefile)")


def _archive():
    """(reader, entry names with / separators) of the PyInstaller archive embedded in Ultron.exe."""
    from PyInstaller.archive.readers import CArchiveReader
    reader = CArchiveReader(str(EXE))
    return reader, {n.replace("\\", "/"): n for n in reader.toc}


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
    assert (EXE.parent / "VERSION").read_text(encoding="utf-8").strip() == __version__
    assert EXE.stat().st_size > 50 * 1024 * 1024


@built
def test_no_secret_or_personal_files_in_the_build():
    _, names = _archive()
    leaked = []
    for name in names:
        low = name.rsplit("/", 1)[-1].lower()
        if low == ".env.example":  # the blank template is shipped on purpose
            continue
        if (low == ".env" or low.startswith(".env.") or low in SECRET_NAMES
                or low.startswith(SECRET_PREFIXES) or low.endswith(SECRET_SUFFIXES)):
            leaked.append(name)
    assert not leaked


@built
def test_no_key_shaped_strings_in_the_bundled_app_files():
    reader, names = _archive()
    own = [n for k, n in names.items() if k.startswith(("ui/", "prompts/")) or k == ".env.example"]
    assert own
    assert not [n for n in own if KEY_SHAPE.search(reader.extract(n))]


@built
def test_required_ui_and_prompt_assets_are_bundled():
    _, names = _archive()
    for name in ("ui/index.html", "ui/app.js", "ui/core.js", "ui/style.css", "prompts/system_prompt.txt"):
        assert name in names, name


@built
def test_piper_espeak_data_is_bundled():
    # Missing phontab makes espeak abort the process at TTS preload.
    assert "piper/espeak-ng-data/phontab" in _archive()[1]
