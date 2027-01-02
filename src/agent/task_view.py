"""Moving a window to another virtual desktop through Windows' own Task View.

Windows lets a program move only its own windows (IVirtualDesktopManager refuses the others), so this opens Task View and uses the
'Move to' menu of the window's card through UI Automation: no mouse, and no text of the menu, which depends on the language.
Each step goes on only while Task View is in front and nobody touched the mouse or the keyboard. Nothing is ever tried twice.
The cards carry the titles of all windows: they are compared here and never leave this module, not even in an error or the log (S6).
"""
import time
from contextlib import suppress
from typing import Any, Callable, List, NamedTuple, Tuple

from src.agent import virtual_desktops as vd
from src.agent.screen_find import _automation
from src.config.log import get_logger

logger = get_logger(__name__)

VIEW_CLASS = "XamlExplorerHostIslandWindow"  # also Alt+Tab, which has the focus only while its keys are held
CARDS_ID = "SwitchItemListControl"  # the list of windows; the desktops are in a list of their own
IDLE = 1.0  # seconds without any input before Task View is opened
IDLE_WAIT = 4.0  # seconds to wait for that: the user may just have pressed Enter or clicked Approve
STEP_LIMIT = 1.5  # seconds for each step; the cards stand still after about 0.5
POLL = 0.06  # seconds between two reads that must be the same
LIMIT = 15.0  # seconds for all of it: more than the steps together, so it never goes on after the tool has answered


class Item(NamedTuple):
    name: str
    box: Tuple[int, int, int, int]
    opens: bool  # it has a submenu
    element: Any


# --- what Windows is asked (worker thread only) ---------------------------------------------------------------

def _input_time() -> int:
    """When the last input came, in milliseconds since the start of Windows. Keys pressed by a program count too."""
    import win32api
    return win32api.GetLastInputInfo()


def _idle() -> float:
    import win32api
    last = _input_time()  # first: an input between the two reads must not look like a very long rest
    return ((win32api.GetTickCount() - last) & 0xFFFFFFFF) / 1000


def _view() -> int:
    """Task View's window while it is in front, otherwise 0."""
    import win32gui
    hwnd = win32gui.GetForegroundWindow()
    return hwnd if hwnd and win32gui.GetClassName(hwnd) == VIEW_CLASS else 0


def _find(root: Any, scope: int, condition: Any, lib: Any) -> List[Item]:
    client, _, request, _ = _automation()
    request = request.Clone()
    request.AddProperty(lib.UIA_IsExpandCollapsePatternAvailablePropertyId)
    found, out = root.FindAllBuildCache(scope, condition, request), []
    for i in range(found.Length):
        e = found.GetElement(i)
        r = e.CachedBoundingRectangle
        out.append(Item((e.CachedName or "").strip(), (r.left, r.top, r.right, r.bottom),
                        bool(e.GetCachedPropertyValue(lib.UIA_IsExpandCollapsePatternAvailablePropertyId)), e))
    return out


def _uia() -> Any:
    import comtypes.client
    return comtypes.client.GetModule("UIAutomationCore.dll")


def _cards(view: int) -> List[Item]:
    client, lib = _automation()[0], _uia()
    cards = client.ElementFromHandle(view).FindFirst(lib.TreeScope_Subtree, client.CreatePropertyCondition(lib.UIA_AutomationIdPropertyId, CARDS_ID))
    return _find(cards, lib.TreeScope_Children, client.CreateTrueCondition(), lib) if cards else []


def _menu(view: int) -> List[Item]:
    client, lib = _automation()[0], _uia()
    condition = client.CreatePropertyCondition(lib.UIA_ControlTypePropertyId, lib.UIA_MenuItemControlTypeId)
    return _find(client.ElementFromHandle(view), lib.TreeScope_Subtree, condition, lib)


def _open_menu(item: Item) -> None:
    item.element.QueryInterface(_uia().IUIAutomationElement3).ShowContextMenu()


def _expand(item: Item) -> None:
    lib = _uia()
    item.element.GetCurrentPattern(lib.UIA_ExpandCollapsePatternId).QueryInterface(lib.IUIAutomationExpandCollapsePattern).Expand()


def _choose(item: Item) -> None:
    """Toggle, not DoDefaultAction: in a trial that one did nothing and gave no error."""
    lib = _uia()
    item.element.GetCurrentPattern(lib.UIA_TogglePatternId).QueryInterface(lib.IUIAutomationTogglePattern).Toggle()


# --- the steps (worker thread only) ---------------------------------------------------------------------------

def _wait_idle() -> None:
    end = time.monotonic() + IDLE_WAIT
    while _idle() < IDLE:
        if time.monotonic() > end:
            raise vd.DesktopError("Refused: the mouse or keyboard is in use, and Task View would get in the way. Nothing was moved.")
        time.sleep(0.1)


def _steady(read: Callable[[], List[Item]], ready: Callable[[List[Item]], Any], check: Callable[[], None], problem: str) -> List[Item]:
    """The items once two reads in a row are the same and ``ready``: they appear one by one and then move to their places."""
    from comtypes import COMError
    end, last = time.monotonic() + STEP_LIMIT, None
    while time.monotonic() < end:
        now: List[Item] = []
        with suppress(COMError):  # an item disappeared while it was read
            now = read()
        check()
        seen = [item[:3] for item in now]
        if now and seen == last and ready(now):
            return now
        last = seen
        time.sleep(POLL)
    raise vd.DesktopError(f"Refused: {problem} Nothing was moved.")


def _leave() -> None:
    """Esc closes one menu or Task View. Pressed only while Task View is in front, so never into the user's program."""
    import win32con
    for _ in range(4):
        if not _view():
            return
        vd._press(win32con.VK_ESCAPE)
        vd._wait(lambda: not _view(), 0.5)
    if _view():
        logger.warning("Task View is still open")


def _pick(view: int, hwnd: int, place: int, count: int) -> None:
    """Choose entry number ``place`` in the 'Move to' menu of the window's card."""
    import win32gui
    from comtypes import COMError
    before = _input_time()

    def check() -> None:
        if _view() != view:
            raise vd.DesktopError("Refused: Task View closed before the window could be moved. Nothing was moved.")
        if _input_time() != before:
            raise vd.DesktopError("Refused: the mouse or keyboard was used while Task View was open. Nothing was moved.")

    def same(items: List[Item]) -> List[Item]:
        title = win32gui.GetWindowText(hwnd).strip()  # read each time: some programs change it all the time
        return [item for item in items if title and item.name == title]

    try:
        cards = same(_steady(lambda: _cards(view), same, check, "Task View does not show this window."))
        if len(cards) != 1:
            raise vd.DesktopError("Refused: Task View shows more than one window with this exact title. Nothing was moved.")
        _open_menu(cards[0])
        menu = _steady(lambda: _menu(view), lambda items: sum(i.opens for i in items) == 1, check, "the window's menu in Task View is not as expected.")
        _expand(next(item for item in menu if item.opens))
        # every desktop but the one that is shown, in their order, and then 'New desktop'
        entries = _steady(lambda: _menu(view), lambda items: len(items) == count and not any(i.opens for i in items), check,
                          "the 'Move to' menu does not list the number of desktops Windows has.")
        check()
    except COMError as err:
        raise vd.DesktopError("Refused: Task View did not answer. Nothing was moved.") from err
    with suppress(COMError):  # it may have worked all the same: only the desktop read afterwards counts
        _choose(entries[place])


def _move(hwnd: int, number: int) -> Tuple[bool, int, int]:
    import win32con
    from comtypes import COMError
    _wait_idle()
    shown, count, where = vd._locate([hwnd])
    vd._check_exists(number, count)
    if hwnd not in where:
        raise vd.DesktopError("Refused: this window is on no single desktop (it may be shown on all of them). Nothing was moved.")
    if where[hwnd] == number:
        raise vd.DesktopError(f"Not moved: the window is already on desktop {number}.")
    if where[hwnd] != shown:
        raise vd.DesktopError(f"Not moved: the window is on desktop {where[hwnd]} and desktop {shown} is shown. Task View can only move "
                              f"windows of the desktop that is shown: go to desktop {where[hwnd]} with switch_desktop first.")
    if _view():
        raise vd.DesktopError("Refused: Task View is already open. Nothing was moved.")
    target = vd._read()[0][number - 1]
    vd._press(win32con.VK_LWIN, win32con.VK_TAB)
    try:
        if not vd._wait(lambda: bool(_view())):
            raise vd.DesktopError("Refused: Task View did not open. Nothing was moved.")
        _pick(_view(), hwnd, number - 1 - (number > shown), count)
    finally:
        _leave()

    def there() -> bool:
        with suppress(COMError):  # the window was closed meanwhile
            return bytes(vd._manager().GetWindowDesktopId(hwnd)) == target
        return False
    return vd._wait(there), vd._read()[1], count


def move(hwnd: int, number: int) -> Tuple[bool, int, int]:
    """(Windows confirms that the window is on desktop ``number`` now, desktop that is shown, number of desktops).

    Raises DesktopError when nothing was chosen in the menu."""
    done, shown, count = vd._ask(_move, hwnd, number, limit=LIMIT)
    logger.info("Task View: move to desktop %d of %d %s", number, count, "confirmed" if done else "not confirmed")
    return done, shown, count
