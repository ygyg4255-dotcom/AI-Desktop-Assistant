"""Locations for runtime state (kept out of the project folder / OneDrive sync, audit S8)."""
import os
import shutil
from pathlib import Path
from typing import Optional

_LEGACY_ROOT = Path(__file__).resolve().parent.parent.parent


def get_runtime_dir() -> Path:
    """Per-user data dir. ALTRON_DATA_DIR overrides it (used by tests)."""
    override = os.environ.get("ALTRON_DATA_DIR")
    return Path(override) if override else Path.home() / ".ai-desktop-assistant"


def get_desktop_dir() -> Path:
    """Real Desktop folder: Windows Shell API, then OneDrive/Desktop, then ~/Desktop."""
    if os.name == "nt":
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(260)
            # 0x0010 = CSIDL_DESKTOPDIRECTORY; returns S_OK (0) on success
            if ctypes.windll.shell32.SHGetFolderPathW(None, 0x0010, None, 0, buf) == 0 and Path(buf.value).is_dir():
                return Path(buf.value)
        except (OSError, AttributeError):
            pass  # fall through to the home-based guesses
    home = Path.home()
    cands = [home / "OneDrive" / "Desktop", home / "Desktop"]
    return next((c for c in cands if c.is_dir()), cands[-1])


# Windows Known Folder ids for the shorthand folders the file tools accept.
_KNOWN_FOLDER_GUIDS = {
    "documents": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
    "downloads": "{374DE290-123F-4565-9164-39C4925E467B}",
    "pictures": "{33E28130-4E1E-4676-835A-98395C3BC3BB}",
    "music": "{4BD8D571-6D19-48D3-BE97-422220080E43}",
    "videos": "{18989B1D-99B5-42FD-8EE3-ECC9B62E4C65}",
}
KNOWN_FOLDER_NAMES = ("desktop",) + tuple(_KNOWN_FOLDER_GUIDS)


def _shell_known_folder(name: str) -> Optional[Path]:
    """SHGetKnownFolderPath for ``name`` (follows OneDrive/Known Folder Move redirection); None if unavailable."""
    if os.name != "nt" or name not in _KNOWN_FOLDER_GUIDS:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [("a", wintypes.DWORD), ("b", wintypes.WORD), ("c", wintypes.WORD), ("d", ctypes.c_ubyte * 8)]

        ole32, shell32 = ctypes.WinDLL("ole32"), ctypes.WinDLL("shell32")  # private handles: no shared argtypes
        ole32.CLSIDFromString.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(GUID)]
        ole32.CLSIDFromString.restype = ctypes.c_long
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ole32.CoTaskMemFree.restype = None
        shell32.SHGetKnownFolderPath.argtypes = [ctypes.POINTER(GUID), wintypes.DWORD, wintypes.HANDLE,
                                                 ctypes.POINTER(ctypes.c_void_p)]
        shell32.SHGetKnownFolderPath.restype = ctypes.c_long
        guid, out = GUID(), ctypes.c_void_p()
        if ole32.CLSIDFromString(_KNOWN_FOLDER_GUIDS[name], ctypes.byref(guid)) != 0:
            return None
        try:
            if shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(out)) != 0 or not out.value:
                return None
            path = Path(ctypes.wstring_at(out.value))
        finally:
            if out.value:
                ole32.CoTaskMemFree(out)
        return path if path.is_dir() else None
    except (OSError, AttributeError, ValueError):
        return None


def get_known_folder(name: str) -> Path:
    """The ONE resolver for Desktop/Documents/Downloads/Pictures/Music/Videos, used by every file tool.

    Windows Shell API first (so a OneDrive-redirected folder wins), then ~/OneDrive/<Name> if it
    exists, else ~/<Name>.
    """
    key = str(name).strip().lower()
    if key not in KNOWN_FOLDER_NAMES:
        raise ValueError(f"Unknown folder: {name!r}")
    if key == "desktop":
        return get_desktop_dir()
    shell = _shell_known_folder(key)
    if shell is not None:
        return shell
    home, title = Path.home(), key.capitalize()
    cands = [home / "OneDrive" / title, home / title]
    return next((c for c in cands if c.is_dir()), cands[-1])


def is_network_path(value: object) -> bool:
    """True for UNC/device paths (\\\\host\\share, //host, \\\\?\\, \\\\.\\, mixed slashes), also after %VAR%
    expansion. Merely touching one (exists/realpath) can send the user's NTLM hash to the remote host."""
    raw = str(value or "").strip().strip('"').strip()
    return any(len(s) >= 2 and s[0] in "\\/" and s[1] in "\\/" for s in (raw, os.path.expandvars(raw)))


def reject_network_path(value: object) -> None:
    """Raise ValueError for a UNC/device path, before any filesystem call."""
    if is_network_path(value):
        raise ValueError("Network (UNC) and device paths are not allowed; use a local path.")


def runtime_file(name: str) -> Path:
    """Path of a runtime file in the data dir, migrating a legacy project-root copy once."""
    target = get_runtime_dir() / name
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        legacy = _LEGACY_ROOT / name
        if not target.exists() and legacy.is_file() and legacy.resolve() != target.resolve():
            shutil.move(str(legacy), str(target))
    except OSError:
        pass
    return target
