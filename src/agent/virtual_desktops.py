"""Windows' virtual desktops: which one is shown, which window is on which, and going to another one.

Only the documented IVirtualDesktopManager, plus the two registry values where Explorer keeps the order of the desktops and
the one it shows. On demand only: nothing runs between two questions. This module handles window handles and desktop
numbers, never titles, so its log lines cannot contain one (S6).
"""
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from typing import Any, Callable, Dict, List, Sequence, Tuple

from src.agent.screen_find import _join_mta
from src.config.log import get_logger

logger = get_logger(__name__)

_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\VirtualDesktops"
LIMIT = 5.0  # seconds for one question: Explorer answers in milliseconds unless it hangs
SWITCH_LIMIT = 1.5  # seconds Windows gets to show the other desktop; it needs about 0.1
SETTLE = 0.1  # seconds after our window is gone, before the desktop is read for the answer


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


def _switch(number: int) -> Tuple[int, int, int]:
    """Windows shows the desktop of the window that gets the focus, so a small one of our own goes there and takes it."""
    import ctypes
    import win32con
    import win32gui
    from comtypes import GUID
    order, before = _read()
    if not 1 <= number <= len(order):
        raise DesktopError(f"There is no desktop {number}: Windows has {len(order)}.")
    if number == before:
        return before, before, len(order)
    user32 = ctypes.windll.user32
    left, top = user32.GetSystemMetrics(win32con.SM_XVIRTUALSCREEN), user32.GetSystemMetrics(win32con.SM_YVIRTUALSCREEN)
    hwnd = win32gui.CreateWindowEx(0, "Static", "Ultron", win32con.WS_OVERLAPPEDWINDOW, left - 400, top - 400, 200, 100, 0, 0, 0, None)
    try:
        win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)  # Windows moves only windows that are shown
        _manager().MoveWindowToDesktop(hwnd, ctypes.byref(GUID.from_buffer_copy(order[number - 1])))
        if not user32.SetForegroundWindow(hwnd):  # refused while another program has the focus, unless the last input was ours:
            user32.mouse_event(win32con.MOUSEEVENTF_MOVE, 0, 0, 0, 0)  # so send one that moves the mouse by 0 pixels
            user32.SetForegroundWindow(hwnd)
        # What it returned is no proof: the desktop itself is read.
        end = time.monotonic() + SWITCH_LIMIT
        while _read()[1] != number and time.monotonic() < end:
            win32gui.PumpWaitingMessages()
            time.sleep(0.01)
    finally:
        win32gui.DestroyWindow(hwnd)  # the focus goes to the window in front on that desktop
    time.sleep(SETTLE)
    return before, _read()[1], len(order)


# --- for the tools --------------------------------------------------------------------------------------------

def _ask(job: Callable, *args: Any) -> Any:
    task = _worker.submit(job, *args)
    try:
        return task.result(LIMIT)
    except DesktopError:
        raise
    except Exception as err:  # COM, or no answer in time
        task.cancel()
        logger.warning("Virtual desktops: %s failed (%s)", job.__name__.strip("_"), type(err).__name__)
        raise DesktopError("Windows did not answer the question about its virtual desktops.") from err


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
