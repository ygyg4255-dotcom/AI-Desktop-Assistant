"""Windows' virtual desktops: which one is shown, which window is on which, going to another one, adding and closing one.

Only the documented IVirtualDesktopManager, plus the two registry values where Explorer keeps the order of the desktops and
the one it shows, and Windows' own shortcuts to add and close one. On demand only: nothing runs between two questions.
This module handles window handles and desktop numbers, never titles, so its log lines cannot contain one (S6).
"""
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from functools import lru_cache
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from src.agent.screen_find import _join_mta
from src.config.log import get_logger

logger = get_logger(__name__)

_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\VirtualDesktops"
LIMIT = 5.0  # seconds for one question: Explorer answers in milliseconds unless it hangs
SWITCH_LIMIT = 1.5  # seconds Windows gets to show, add or close a desktop; it needs about 0.1
SETTLE = 0.1  # seconds after our window is gone, before the desktop is read for the answer
NEW_SETTLE = 0.6  # the same after adding one: for about 0.35 Explorer ignores every request to go to another desktop


class DesktopError(Exception):
    """The message is safe to show the user."""


# A thread of its own (COM objects belong to the thread that made them). It starts with the first question and then sleeps.
_worker = ThreadPoolExecutor(1, thread_name_prefix="virtual-desktops", initializer=_join_mta)


# --- what Windows is asked (worker thread only) ---------------------------------------------------------------

def _read() -> Tuple[List[bytes], int]:
    """(ids of the desktops in their order, number of the one that is shown)."""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _KEY) as key:
            ids, shown = (winreg.QueryValueEx(key, name)[0] for name in ("VirtualDesktopIDs", "CurrentVirtualDesktop"))
        order = [ids[i:i + 16] for i in range(0, len(ids), 16)]
        return order, order.index(shown) + 1
    except (OSError, TypeError, ValueError) as err:
        raise DesktopError("Windows does not say which virtual desktop is shown.") from err


@lru_cache(maxsize=None)
def _interface() -> Any:
    from ctypes import POINTER, wintypes
    from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

    class IVirtualDesktopManager(IUnknown):
        _iid_ = GUID("{A5CD92FF-29BE-454C-8D04-D82879FB3F1B}")
        _methods_ = [  # all three, in this order: it is the layout of the interface
            COMMETHOD([], HRESULT, "IsWindowOnCurrentVirtualDesktop",
                      (["in"], wintypes.HWND, "window"), (["out"], POINTER(wintypes.BOOL), "answer")),
            COMMETHOD([], HRESULT, "GetWindowDesktopId", (["in"], wintypes.HWND, "window"), (["out"], POINTER(GUID), "desktop")),
            COMMETHOD([], HRESULT, "MoveWindowToDesktop", (["in"], wintypes.HWND, "window"), (["in"], POINTER(GUID), "desktop")),
        ]
    return IVirtualDesktopManager


def _manager() -> Any:
    """A new one per question: an old one is dead once Explorer has restarted."""
    from comtypes import GUID, CoCreateInstance
    return CoCreateInstance(GUID("{AA509086-5CA9-4C25-8F95-589D3C07B48A}"), _interface())


def _locate(windows: Sequence[int]) -> Tuple[int, int, Dict[int, int]]:
    from comtypes import COMError
    order, shown = _read()
    manager, where = _manager(), {}
    for hwnd in windows:
        try:
            desktop = bytes(manager.GetWindowDesktopId(hwnd))
        except COMError:  # not the window of an app, or closed meanwhile
            continue
        if desktop in order:
            where[hwnd] = order.index(desktop) + 1
    return shown, len(order), where


def _check_exists(number: int, count: int) -> None:
    if not 1 <= number <= count:
        raise DesktopError(f"There is no desktop {number}: Windows has {count}.")


def check_close(number: int, count: int) -> None:
    """Raises DesktopError. Asked before the user is, and again right before the desktop is closed."""
    _check_exists(number, count)
    if count == 1:
        raise DesktopError("Refusing to close the only desktop.")


def _wait(done: Callable[[], bool], limit: Optional[float] = None) -> bool:
    """Give Windows up to SWITCH_LIMIT (or ``limit``) seconds. What a call returned is no proof: ``done`` reads the desktops."""
    import win32gui
    end = time.monotonic() + (limit or SWITCH_LIMIT)
    while time.monotonic() < end:
        with suppress(DesktopError):  # Explorer writes its two values one after the other: a read in between fails
            if done():
                return True
        win32gui.PumpWaitingMessages()
        time.sleep(0.01)
    return False


def _shows(desktop: bytes) -> bool:
    order, shown = _read()
    return order[shown - 1] == desktop


@contextmanager
def _focus_on(desktop: bytes) -> Iterator[None]:
    """Windows shows the desktop of the window that gets the focus, so a small one of our own goes there and takes it."""
    import ctypes
    import win32con
    import win32gui
    from comtypes import GUID
    user32 = ctypes.windll.user32
    left, top = user32.GetSystemMetrics(win32con.SM_XVIRTUALSCREEN), user32.GetSystemMetrics(win32con.SM_YVIRTUALSCREEN)
    hwnd = win32gui.CreateWindowEx(0, "Static", "Ultron", win32con.WS_OVERLAPPEDWINDOW, left - 400, top - 400, 200, 100, 0, 0, 0, None)
    try:
        win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)  # Windows moves only windows that are shown
        _manager().MoveWindowToDesktop(hwnd, ctypes.byref(GUID.from_buffer_copy(desktop)))
        if not user32.SetForegroundWindow(hwnd):  # refused while another program has the focus, unless the last input was ours:
            user32.mouse_event(win32con.MOUSEEVENTF_MOVE, 0, 0, 0, 0)  # so send one that moves the mouse by 0 pixels
            user32.SetForegroundWindow(hwnd)
        yield
    finally:
        win32gui.DestroyWindow(hwnd)  # the focus goes to the window in front on the desktop that is shown


def _press(*keys: int) -> None:
    import ctypes
    import win32con
    for code in keys:
        ctypes.windll.user32.keybd_event(code, 0, 0, 0)
    for code in reversed(keys):
        ctypes.windll.user32.keybd_event(code, 0, win32con.KEYEVENTF_KEYUP, 0)


def _switch(number: int) -> Tuple[int, int, int]:
    order, before = _read()
    _check_exists(number, len(order))
    if number == before:
        return before, before, len(order)
    with _focus_on(order[number - 1]):
        _wait(lambda: _shows(order[number - 1]))
    time.sleep(SETTLE)
    return before, _read()[1], len(order)


def _create() -> Tuple[int, int, int]:
    import win32con
    order, shown = _read()
    with _focus_on(order[shown - 1]):  # a key Windows does not take goes to our own window, not to the user's program
        _press(win32con.VK_LWIN, win32con.VK_CONTROL, ord("D"))
        _wait(lambda: len(_read()[0]) > len(order))
    time.sleep(NEW_SETTLE)
    now, shown = _read()
    return len(order), len(now), shown


def _close(number: int) -> Tuple[int, int, int]:
    import win32con
    order, _ = _read()
    check_close(number, len(order))
    desktop = order[number - 1]
    with _focus_on(desktop):
        if not _wait(lambda: _shows(desktop)):  # the keys close the desktop that is shown, whichever it is
            raise DesktopError(f"Not closed: Windows did not switch to desktop {number}.")
        _press(win32con.VK_LWIN, win32con.VK_CONTROL, win32con.VK_F4)
        _wait(lambda: desktop not in _read()[0])
    time.sleep(SETTLE)
    now, shown = _read()
    return len(order), len(now), shown


# --- for the tools --------------------------------------------------------------------------------------------

def _ask(job: Callable, *args: Any, limit: Optional[float] = None) -> Any:
    task = _worker.submit(job, *args)
    try:
        return task.result(limit or LIMIT)
    except DesktopError:
        raise
    except Exception as err:  # COM, or no answer in time
        task.cancel()
        logger.warning("Virtual desktops: %s failed (%s)", job.__name__.strip("_"), type(err).__name__)
        late = " (timed out)" if isinstance(err, TimeoutError) else ""  # it may still happen: recovery.py asks before a repeat
        raise DesktopError(f"Windows did not answer the question about its virtual desktops{late}.") from err


def locate(windows: Sequence[int]) -> Tuple[int, int, Dict[int, int]]:
    """(desktop that is shown, number of desktops, {window: its desktop}). Left out: windows that are on no single desktop,
    such as background windows of Windows, suspended apps and windows pinned to all desktops."""
    shown, count, where = _ask(_locate, windows)
    logger.info("Virtual desktops: %d of %d is shown, %d window(s) found", shown, count, len(where))
    return shown, count, where


def switch(number: int) -> Tuple[int, int, int]:
    """(desktop before, desktop that is shown now as read back from Windows, number of desktops)."""
    before, now, count = _ask(_switch, number)
    logger.info("Virtual desktops: asked for %d, was %d, now %d", number, before, now)
    return before, now, count


def create() -> Tuple[int, int, int]:
    """(number of desktops before, number now as read back from Windows, desktop that is shown now)."""
    before, count, shown = _ask(_create)
    logger.info("Virtual desktops: one more asked for, %d before, %d now", before, count)
    return before, count, shown


def close(number: int) -> Tuple[int, int, int]:
    """Same answer as ``create``. Windows moves the windows of a closed desktop to the one next to it."""
    before, count, shown = _ask(_close, number)
    logger.info("Virtual desktops: closing %d asked for, %d before, %d now", number, before, count)
    return before, count, shown
