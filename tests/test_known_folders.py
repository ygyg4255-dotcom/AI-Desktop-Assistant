"""Known Folders: Desktop/Documents/Downloads resolve to ONE real directory for every file tool,
even when Windows redirects them under OneDrive (the file_move -> file_delete mismatch seen live)."""
from pathlib import Path

import pytest

from src.agent import tools
from src.config import paths


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Fake home where only Documents is redirected to OneDrive (Downloads stays local)."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(paths, "_shell_known_folder", lambda name: None)  # exercise the fallback chain
    monkeypatch.setattr(tools.files, "get_desktop_dir", lambda: tmp_path / "Desktop")
    monkeypatch.setattr(tools.comms, "get_desktop_dir", lambda: tmp_path / "Desktop")
    monkeypatch.setattr(tools.files, "_recycle", lambda p: p.unlink())  # never touch the real Recycle Bin
    (tmp_path / "OneDrive" / "Documents").mkdir(parents=True)
    (tmp_path / "Downloads").mkdir()
    return tmp_path


def test_fallback_prefers_onedrive_then_plain_home(home):
    assert paths.get_known_folder("documents") == home / "OneDrive" / "Documents"
    assert paths.get_known_folder("Downloads") == home / "Downloads"
    assert paths.get_known_folder("pictures") == home / "Pictures"  # neither exists -> plain default


def test_shell_api_result_wins_over_guesses(home, monkeypatch):
    elsewhere = home / "D_drive_docs"
    elsewhere.mkdir()
    monkeypatch.setattr(paths, "_shell_known_folder", lambda name: elsewhere if name == "documents" else None)
    assert paths.get_known_folder("documents") == elsewhere


def test_unknown_folder_is_rejected():
    with pytest.raises(ValueError):
        paths.get_known_folder("windows")


def test_real_shell_lookup_never_raises():
    for name in paths.KNOWN_FOLDER_NAMES:  # smoke test on the real OS API (no crash, a Path back)
        assert isinstance(paths.get_known_folder(name), Path)


@pytest.mark.parametrize("spelling", [
    "documents/a.txt", "Documents\\a.txt", "~/Documents/a.txt", "~\\documents\\a.txt",
    "{home}/Documents/a.txt",  # the literal, un-redirected C:\Users\me\Documents\a.txt
])
def test_every_spelling_resolves_to_the_onedrive_documents(home, spelling):
    expected = home / "OneDrive" / "Documents" / "a.txt"
    assert tools.resolve_user_path(spelling.format(home=home)) == expected


def test_downloads_and_foreign_paths_are_left_alone(home, tmp_path):
    assert tools.resolve_user_path("downloads/x.zip") == home / "Downloads" / "x.zip"
    other = tmp_path.parent / "elsewhere" / "Documents" / "a.txt"
    assert tools.resolve_user_path(str(other)) == other  # only the user's own home is remapped


def test_move_then_delete_find_the_same_file(home):
    """Regression: file_move to 'Documents' then file_delete of '~/Documents/..' must hit the same file."""
    src = home / "Desktop" / "note.txt"
    src.parent.mkdir()
    src.write_text("hello")
    moved = tools.handle_file_move({"source": str(src), "destination": "~/Documents/note.txt"}, approved=True)
    assert moved.success, moved.error
    real = home / "OneDrive" / "Documents" / "note.txt"
    assert real.read_text() == "hello" and not (home / "Documents").exists()

    for spelling in ("documents/note.txt", str(home / "Documents" / "note.txt")):
        read = tools.handle_file_read({"path": spelling}, approved=True)
        assert read.success and "hello" in str(read.output), spelling
    deleted = tools.handle_file_delete({"path": str(home / "Documents" / "note.txt")}, approved=True)
    assert deleted.success, deleted.error
    assert not real.exists()


def test_file_search_and_list_use_the_same_resolver(home):
    (home / "OneDrive" / "Documents" / "budget.txt").write_text("x")
    found = tools.handle_file_search({"query": "budget", "directory": "documents"})
    assert found.success and found.output["count"] == 1
    listed = tools.handle_file_list({"directory": "~/Documents"})
    assert listed.success and "budget.txt" in str(listed.output)
