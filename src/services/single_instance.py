"""One Ultron per Windows session: a named mutex held for the life of the process."""
import ctypes
import sys
from ctypes import wintypes

from src.config.log import get_logger

logger = get_logger(__name__)

MUTEX_NAME = r"Local\UltronDesktopAssistant"  # source and exe share it: they share the data dir and the Telegram bot
_ERROR_ACCESS_DENIED = 5
_ERROR_ALREADY_EXISTS = 183
_handle = None  # never closed: Windows frees the mutex when the process ends, even after a crash


def acquire(name: str = MUTEX_NAME) -> bool:
    """True when this process is now the only instance, False when another one is running."""
    global _handle
    if sys.platform != "win32":
        return True
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    ctypes.set_last_error(0)
    handle = kernel32.CreateMutexW(None, False, name)
    error = ctypes.get_last_error()
    if handle and error != _ERROR_ALREADY_EXISTS:
        _handle = handle
        return True
    if handle:
        kernel32.CloseHandle(handle)
        return False
    if error == _ERROR_ACCESS_DENIED:  # held by an instance started as administrator
        return False
    logger.warning("Could not create the single-instance mutex (error %s); starting anyway", error)
    return True
