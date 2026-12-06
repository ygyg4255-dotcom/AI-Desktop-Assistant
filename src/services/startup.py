"""Start-with-Windows via HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run (no admin needed)."""
import sys
from pathlib import Path

from src.config.log import get_logger

logger = get_logger(__name__)

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "Ultron"
_MAIN = Path(__file__).resolve().parent.parent.parent / "main.py"


def supported() -> bool:
    return sys.platform == "win32"


def launch_command() -> str:
    """Frozen exe: the exe itself. Script: pythonw.exe (no console window) + main.py."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    return f'"{pythonw if pythonw.exists() else exe}" "{_MAIN}"'


def is_enabled() -> bool:
    """The real registry state: the value exists (any command, so a moved install still shows as on)."""
    if not supported():
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, VALUE_NAME)
        return True
    except FileNotFoundError:
        return False
    except OSError as err:
        logger.warning("Could not read the startup registry entry: %s", type(err).__name__)
        return False


def set_enabled(enabled: bool) -> None:
    """Raises OSError when the registry write fails (never swallowed)."""
    if not supported():
        raise OSError("Start with Windows is only available on Windows")
    import winreg
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, launch_command())
        else:
            try:
                winreg.DeleteValue(key, VALUE_NAME)
            except FileNotFoundError:
                pass  # already off
    logger.info("Start with Windows %s", "enabled" if enabled else "disabled")
