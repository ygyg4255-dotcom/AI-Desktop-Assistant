"""Window management, desktop icons, GUI automation (pyautogui) and the clipboard manager."""
from typing import Dict, Any, List, Optional
import os
import time
import platform
import re
from src.config.log import get_logger, redact_secrets
import src.agent.screen_geometry as geo
import src.agent.screen_find as screen_find
import src.agent.task_view as task_view
import src.agent.virtual_desktops as virtual_desktops
from src.agent.permissions import foreground_is_password_prompt, foreground_is_shell, needs_approval_gui_hotkey, needs_approval_gui_type, protected_process_reason
from src.agent.local_router import parse_move_command
from src.agent.vision import MAX_WIDTH
from src.agent.tools.base import ToolResult

logger = get_logger(__name__)


WINDOW_ACTIONS = ("list", "focus", "minimize", "maximize", "get_rect", "move", "resize", "restore")
_RECT_TOLERANCE = 2  # pixels: Windows rounds on scaled displays
MAX_TITLE = 150  # characters of a window title in workspace_status
_placed: Dict[tuple, tuple] = {}  # (hwnd, pid) -> (state before Ultron's first change, state Ultron left it in)


def _window_state(hwnd: int) -> Dict[str, Any]:
    """Where the window is now, in the physical pixels gui_click uses. A minimized one reports the place it returns to."""
    import win32gui
    geo.ensure_dpi_aware()
    placement = win32gui.GetWindowPlacement(hwnd)
    state = {2: "minimized", 3: "maximized"}.get(placement[1], "normal")
    left, top, right, bottom = placement[4] if state == "minimized" else win32gui.GetWindowRect(hwnd)
    return {"x": left, "y": top, "width": right - left, "height": bottom - top, "state": state}


def _work_area(hwnd: int) -> tuple:
    """(left, top, right, bottom) of the monitor the window is on, without its taskbar."""
    import win32api
    import win32con
    geo.ensure_dpi_aware()
    return win32api.GetMonitorInfo(win32api.MonitorFromWindow(hwnd, win32con.MONITOR_DEFAULTTONEAREST))["Work"]


def _place_text(s: Dict[str, Any]) -> str:
    return f"x={s['x']}, y={s['y']}, {s['width']}x{s['height']}" + ("" if s["state"] == "normal" else f" ({s['state']})")


def _change_window(hwnd: int, title: str, wanted: Dict[str, Any], apply) -> ToolResult:
    """Run ``apply``, read the window back from Windows and report what was read, never what was asked for.

    ``wanted`` is the part of ``_window_state`` that has to be true afterwards.
    """
    def done(now: Dict[str, Any]) -> bool:
        return all(now[k] == v if k == "state" else abs(now[k] - v) <= _RECT_TOLERANCE for k, v in wanted.items())

    before, key, refused = _window_state(hwnd), (hwnd, _window_pid(hwnd)), ""
    home, left_in = _placed.get(key, (None, None))
    if left_in != before:  # moved by the user since (or never by Ultron): this is its place now
        home = before
    try:
        apply()
    except Exception as err:  # e.g. access denied: the app runs as administrator
        refused = f" Windows refused: {err}"
    for _ in range(20):  # apps may apply a change late: up to 1 s
        after = _window_state(hwnd)
        if done(after):
            break
        time.sleep(0.05)
    if after != before:
        _placed[key] = (home, after)
    ok, changed = done(after), after != before
    logger.info("Window change %s: %s -> %s", "verified" if ok else "NOT done", _place_text(before), _place_text(after))
    out = {"window_title": title, "hwnd": hwnd, "before": before, "after": after, "changed": changed, "verified": ok}
    if ok:
        out["message"] = (f"'{title}' is now at {_place_text(after)} (it was at {_place_text(before)})." if changed else
                          f"'{title}' was already at {_place_text(after)}; nothing changed.")
        return ToolResult(success=True, output=out)
    asked = _place_text({**after, **wanted})
    return ToolResult(success=False, output=out, error=(
        f"Only partly done: asked for {asked}, but '{title}' is now at {_place_text(after)} (it was at {_place_text(before)})."
        if changed else f"Not done: asked for {asked}, but '{title}' is still at {_place_text(after)}.") + refused)


def _place_window(hwnd: int, title: str, x: int, y: int, width: int, height: int) -> ToolResult:
    import win32con
    import win32gui

    def apply() -> None:
        if _window_state(hwnd)["state"] != "normal":  # a maximized window ignores or distorts a move
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32gui.MoveWindow(hwnd, x, y, width, height, True)
    return _change_window(hwnd, title, {"x": x, "y": y, "width": width, "height": height, "state": "normal"}, apply)


def _show_window(hwnd: int, title: str, state: str) -> ToolResult:
    import win32con
    import win32gui
    command = {"maximized": win32con.SW_MAXIMIZE, "minimized": win32con.SW_MINIMIZE, "normal": win32con.SW_RESTORE}[state]
    return _change_window(hwnd, title, {"state": state}, lambda: win32gui.ShowWindow(hwnd, command))


def _move_or_resize(hwnd: int, title: str, params: Dict[str, Any]) -> ToolResult:
    """Exact placement; x, y, width and height that are not given stay as they are."""
    import win32api
    import win32con
    keys = ("x", "y", "width", "height")
    needed = keys[:2] if params["action"] == "move" else keys[2:]
    if all(params.get(k) is None for k in needed):
        return ToolResult(success=False, output=None, error=f"{params['action']} needs {' or '.join(needed)}")
    now = _window_state(hwnd)
    if now["state"] == "maximized":  # its borders are past the screen edge: start from the visible area
        left, top, right, bottom = _work_area(hwnd)
        now = {"x": left, "y": top, "width": right - left, "height": bottom - top}
    try:
        x, y, w, h = (now[k] if params.get(k) is None else int(float(params[k])) for k in keys)
    except (TypeError, ValueError, OverflowError):
        return ToolResult(success=False, output=None, error="x, y, width and height must be numbers (screen pixels)")
    if w <= 0 or h <= 0:
        return ToolResult(success=False, output=None, error="width and height must be larger than 0")
    inset = min(60, w // 3)  # enough of the title bar stays reachable with the mouse
    if not win32api.MonitorFromRect((x + inset, y, x + w - inset, y + 30), win32con.MONITOR_DEFAULTTONULL):
        return ToolResult(success=False, output=None, error=f"Not done: {w}x{h} at x={x}, y={y} is off the screen")
    return _place_window(hwnd, title, x, y, w, h)


def _restore_window(hwnd: int, title: str) -> ToolResult:
    """Back to where it was before Ultron changed it; otherwise only out of minimized / maximized."""
    import win32gui
    now, key = _window_state(hwnd), (hwnd, _window_pid(hwnd))
    home, left_in = _placed.get(key, (None, None))
    if home and left_in == now:
        target = home
    elif now["state"] == "normal":
        return ToolResult(success=False, output={"window_title": title, "hwnd": hwnd}, error=(
            f"Not done: '{title}' is not minimized or maximized, and there is no earlier position to go back to: "
            "Ultron did not move it, or the user moved it since"))
    else:  # flag 2: this minimized window comes back maximized
        target = {"state": "maximized" if now["state"] == "minimized" and win32gui.GetWindowPlacement(hwnd)[0] & 2 else "normal"}
    if target["state"] == "normal" and "x" in target:
        res = _place_window(hwnd, title, target["x"], target["y"], target["width"], target["height"])
    else:
        res = _show_window(hwnd, title, target["state"])
    if res.success:
        _placed.pop(key, None)
    return res


def handle_window_control(params: Dict[str, Any]) -> ToolResult:
    """Handle window management tool (list, focus, minimize, maximize, get_rect, move, resize, restore)."""
    import platform
    if platform.system() != "Windows":
        return ToolResult(
            success=False,
            output=None,
            error="Window control is only supported on Windows operating systems"
        )

    action = params.get("action", "list").lower()
    target_title = params.get("title", "").strip().lower()
    target_hwnd = params.get("hwnd")

    if action not in WINDOW_ACTIONS:
        return ToolResult(
            success=False,
            output=None,
            error=f"Unsupported action: '{action}'. Choose from {', '.join(map(repr, WINDOW_ACTIONS))}."
        )

    try:
        import ctypes

        user32 = ctypes.windll.user32

        if action == "list":
            windows = [{"hwnd": h, "title": redact_secrets(t)} for h, t in _visible_windows() if target_title in t.lower()]

            return ToolResult(
                success=True,
                output={"windows": windows, "count": len(windows)}
            )

        # Find target hwnd
        hwnd = None
        if target_hwnd is not None:
            try:
                hwnd = int(target_hwnd)
            except ValueError:
                return ToolResult(success=False, output=None, error=f"Invalid hwnd: {target_hwnd}")
        elif target_title:
            candidates = [h for h, t in _visible_windows() if target_title in t.lower()]
            if candidates:
                hwnd = candidates[0]

        if not hwnd or not user32.IsWindow(hwnd):
            return ToolResult(
                success=False,
                output=None,
                error=f"Target window not found matching '{target_title or target_hwnd}'"
            )

        if action in ("get_rect", "move", "resize", "restore"):
            title = dict(_visible_windows()).get(hwnd)
            if title is None:  # a hidden window or one of Ultron's own
                return ToolResult(success=False, output=None, error=f"Target window not found: {hwnd} is not an open window")
            if action == "get_rect":
                left, top, right, bottom = _work_area(hwnd)
                return ToolResult(success=True, output={
                    "window_title": title, "hwnd": hwnd, "rect": _window_state(hwnd),
                    "work_area": {"x": left, "y": top, "width": right - left, "height": bottom - top}})
            return _restore_window(hwnd, title) if action == "restore" else _move_or_resize(hwnd, title, {**params, "action": action})

        SW_MINIMIZE = 6
        SW_MAXIMIZE = 3
        SW_RESTORE = 9

        if action == "focus":
            if user32.IsIconic(hwnd):  # on any other window SW_RESTORE would un-maximize it: a move nobody asked for
                user32.ShowWindow(hwnd, SW_RESTORE)
            user32.SetForegroundWindow(hwnd)
            if user32.GetForegroundWindow() != hwnd:  # Windows' foreground lock can refuse
                return ToolResult(success=False, output=None,
                                  error="Windows refused to bring the window to the foreground (focus not verified)")
            return ToolResult(
                success=True,
                output={"action": "focus", "hwnd": hwnd, "message": "Window brought to foreground"}
            )
        elif action == "minimize":
            user32.ShowWindow(hwnd, SW_MINIMIZE)
            if not user32.IsIconic(hwnd):
                return ToolResult(success=False, output=None, error="Window did not minimize (not verified)")
            return ToolResult(
                success=True,
                output={"action": "minimize", "hwnd": hwnd, "message": "Window minimized"}
            )
        elif action == "maximize":
            user32.ShowWindow(hwnd, SW_MAXIMIZE)
            if not user32.IsZoomed(hwnd):
                return ToolResult(success=False, output=None, error="Window did not maximize (not verified)")
            return ToolResult(
                success=True,
                output={"action": "maximize", "hwnd": hwnd, "message": "Window maximized"}
            )
    except Exception as e:
        return ToolResult(success=False, output=None, error=str(e))


def find_matching_window(query: str) -> Optional[tuple]:
    """Find visible top-level window HWND and title matching query."""
    import win32gui
    import win32process
    import difflib

    query_raw = (query or "").strip().lower()
    if not query_raw or query_raw in ("active", "current", "foreground", "النشطة", "الحالية", "المفتوحة حاليا"):
        fg = win32gui.GetForegroundWindow()
        if fg and win32gui.IsWindowVisible(fg):
            return fg, win32gui.GetWindowText(fg)
        return None

    candidates = []
    for hwnd, title in _visible_windows():
        proc_name = ""
        try:
            import psutil
            pid = win32process.GetWindowThreadProcessId(hwnd)[1]
            if pid:
                proc_name = psutil.Process(pid).name().lower()
        except Exception:
            logger.debug("find_matching_window: process lookup failed", exc_info=True)
        candidates.append((hwnd, title, proc_name))

    # 1. Exact or substring match in window title
    for hwnd, title, proc_name in candidates:
        if query_raw in title.lower():
            return hwnd, title

    # 2. Match against process name (e.g. "brave", "chrome", "edge", "code", "vscode")
    for hwnd, title, proc_name in candidates:
        clean_proc = proc_name.replace(".exe", "")
        if query_raw in clean_proc or clean_proc in query_raw:
            return hwnd, title

    # 3. Keyword extraction (ignoring Arabic/English stop words)
    stop_words = {
        "نافذة", "نافذه", "المتصفح", "متصفح", "المفتوح", "مفتوح", "المفتوحة", "مفتوحة",
        "على", "علي", "موقع", "صفحة", "برنامج", "تطبيق", "في", "من", "الشاشة", "شاشة",
        "window", "the", "browser", "open", "opened", "app", "application", "on", "at", "to", "site", "webpage", "screen"
    }
    tokens = [w for w in re.split(r'[\s\-_]+', query_raw) if w and w not in stop_words and len(w) > 1]
    for token in tokens:
        for hwnd, title, proc_name in candidates:
            if token in title.lower() or token in proc_name:
                return hwnd, title

    # 4. If query mentions browser ("متصفح" / "browser"), match any open browser window
    if any(b in query_raw for b in ("متصفح", "المتصفح", "browser", "chrome", "brave", "edge", "firefox")):
        browser_names = ("brave", "chrome", "msedge", "edge", "firefox")
        for hwnd, title, proc_name in candidates:
            if any(b in proc_name for b in browser_names) or any(b in title.lower() for b in browser_names):
                return hwnd, title

    # 5. Fuzzy match on title
    for hwnd, title, proc_name in candidates:
        if difflib.SequenceMatcher(None, query_raw, title.lower()).ratio() > 0.45:
            return hwnd, title

    return None


DWMWA_CLOAKED = 14
_IGNORED_TITLES = {"Program Manager", "Default IME", "MSCTFIME UI", "Windows Shell Experience Host",
                   "Windows Input Experience"}


def _is_cloaked(hwnd: int) -> bool:
    """True for windows DWM hides (suspended UWP apps, other virtual desktops). Fails open if the API is unavailable."""
    try:
        import ctypes
        from ctypes import wintypes
        value = wintypes.DWORD(0)
        hr = ctypes.windll.dwmapi.DwmGetWindowAttribute(wintypes.HWND(hwnd), DWMWA_CLOAKED,
                                                        ctypes.byref(value), ctypes.sizeof(value))
        return hr == 0 and value.value != 0
    except Exception:
        logger.debug("DwmGetWindowAttribute unavailable", exc_info=True)
        return False


def _is_background_tool_window(hwnd: int) -> bool:
    """Tool windows that are not taskbar apps (WS_EX_TOOLWINDOW without WS_EX_APPWINDOW)."""
    try:
        import win32con
        import win32gui
        ex = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        return bool(ex & win32con.WS_EX_TOOLWINDOW) and not ex & win32con.WS_EX_APPWINDOW
    except Exception:
        logger.debug("exstyle lookup failed", exc_info=True)
        return False


def _open_windows() -> List[tuple]:
    """(hwnd, title) of the titled top-level user windows in z-order, minimized ones too, on every virtual desktop.

    Suspended apps are in it as well: they are cloaked, like the windows of other desktops, but are on no desktop.
    """
    import win32gui
    out: List[tuple] = []

    def cb(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd):
            return True
        title = win32gui.GetWindowText(hwnd).strip()
        if title and title not in _IGNORED_TITLES and not _is_background_tool_window(hwnd):
            out.append((hwnd, title))
        return True

    win32gui.EnumWindows(cb, None)
    return out


def _visible_windows() -> List[tuple]:
    """(hwnd, title) of the open windows on the virtual desktop that is shown, in z-order.

    The ONE enumerator behind window list/focus/close/move/find, so they never disagree.
    """
    return [w for w in _open_windows() if not _is_cloaked(w[0])]


def _app_name(hwnd: int) -> str:
    import psutil
    try:
        return psutil.Process(_window_pid(hwnd)).name()
    except (psutil.Error, ValueError) as err:  # closed meanwhile
        logger.debug("window's program unknown: %s", type(err).__name__)
        return ""


def _hidden_apps() -> List[str]:
    """Programs that keep a full window hidden, as when they are closed to the tray. Windows knows no desktop for these.

    shortcut: told by the style and size of the window, because Windows has no mark for it; tighten it when a program that
    never shows a window turns up in the list.
    """
    import psutil
    import win32con
    import win32gui
    windows_dir = os.environ.get("SystemRoot", r"C:\Windows").lower() + "\\"
    names = set()

    def cb(hwnd, _):
        try:
            if (win32gui.IsWindowVisible(hwnd) or not win32gui.GetWindowText(hwnd).strip() or win32gui.GetWindow(hwnd, win32con.GW_OWNER)
                    or win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE) & win32con.WS_CAPTION != win32con.WS_CAPTION
                    or _is_background_tool_window(hwnd)):
                return True
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            if right - left < 200 or bottom - top < 150:
                return True
            owner = psutil.Process(_window_pid(hwnd))
            if not owner.exe().lower().startswith(windows_dir) and not protected_process_reason(owner.name()):
                names.add(owner.name())
        except (win32gui.error, psutil.Error, OSError, ValueError) as err:  # closed meanwhile, or not ours to read
            logger.debug("hidden window skipped: %s", type(err).__name__)
        return True

    win32gui.EnumWindows(cb, None)
    return sorted(names, key=str.lower)


def handle_workspace_status(params: Dict[str, Any]) -> ToolResult:
    """What is open on every virtual desktop, read from Windows. No picture is taken and nothing changes."""
    import win32gui
    windows = _open_windows()
    try:
        shown, count, where = virtual_desktops.locate([hwnd for hwnd, _ in windows])
    except virtual_desktops.DesktopError as err:
        return ToolResult(success=False, output=None, error=str(err))
    front, active = win32gui.GetForegroundWindow(), None
    desktops: Dict[int, List[Dict[str, Any]]] = {n: [] for n in range(1, count + 1)}
    for hwnd, title in windows:
        # On no single desktop: pinned to all of them when it can be seen, otherwise a suspended app or a part of Windows.
        number = where.get(hwnd) or (0 if _is_cloaked(hwnd) else shown)
        if not number:
            continue
        window = {"hwnd": hwnd, "title": redact_secrets(title)[:MAX_TITLE], "app": _app_name(hwnd), "minimized": bool(win32gui.IsIconic(hwnd))}
        desktops[number].append(window)
        if hwnd == front:
            active = window
    open_apps = {w["app"] for found in desktops.values() for w in found}
    return ToolResult(success=True, output={
        "current_desktop": shown,
        "desktop_count": count,
        "active_window": active,
        "desktops": [{"number": n, "current": n == shown, "windows": found} for n, found in desktops.items()],
        "hidden_apps": [name for name in _hidden_apps() if name not in open_apps],
        "note": ("Windows are listed front to back. active_window is null when the desktop itself or one of Ultron's own windows has "
                 "the focus. hidden_apps run without an open window (for example in the tray): their desktop is not known."),
    })


def _desktop_number(params: Dict[str, Any]) -> Optional[int]:
    try:
        number = int(float(params.get("number")))
        return number if number == float(params["number"]) else None
    except (TypeError, ValueError, OverflowError):
        return None


def handle_switch_desktop(params: Dict[str, Any]) -> ToolResult:
    """Show another virtual desktop; the answer is the number read back from Windows, never the one asked for."""
    number = _desktop_number(params)
    if number is None:
        return ToolResult(success=False, output=None, error="switch_desktop needs the number of the desktop, for example 2.")
    try:
        before, now, count = virtual_desktops.switch(number)
    except virtual_desktops.DesktopError as err:
        return ToolResult(success=False, output=None, error=str(err))
    out = {"desktop": now, "previous_desktop": before, "desktop_count": count, "changed": now != before, "verified": now == number}
    if now != number:
        return ToolResult(success=False, output=out, error=f"Not done: Windows did not switch, desktop {now} of {count} is still shown.")
    out["message"] = f"Desktop {now} of {count} is shown now (it was {before})." if now != before else f"Desktop {now} is already shown."
    return ToolResult(success=True, output=out)


def _desktops_changed(before: int, count: int, shown: int, done: bool, message: str) -> ToolResult:
    out = {"desktop": shown, "desktop_count": count, "previous_count": before, "verified": done}
    if not done:
        return ToolResult(success=False, output=out, error=f"Not done: the number of desktops was {before} and is {count} now.")
    out["message"] = f"{message} Desktops now: {count}. Desktop {shown} is shown."
    return ToolResult(success=True, output=out)


def handle_create_desktop(params: Dict[str, Any]) -> ToolResult:
    """Add a virtual desktop. Done only when Windows counts one more."""
    try:
        before, count, shown = virtual_desktops.create()
    except virtual_desktops.DesktopError as err:
        return ToolResult(success=False, output=None, error=str(err))
    return _desktops_changed(before, count, shown, count > before, "Added a virtual desktop.")


def handle_close_desktop(params: Dict[str, Any], approved: bool = False) -> ToolResult:
    """Close a virtual desktop; asks first when windows are open on it. Done only when Windows counts one less."""
    number = _desktop_number(params)
    if number is None:
        return ToolResult(success=False, output=None, error="close_desktop needs the number of the desktop, for example 2.")
    try:
        if not approved:
            _, count, where = virtual_desktops.locate([hwnd for hwnd, _ in _open_windows()])
            virtual_desktops.check_close(number, count)  # never ask about a desktop that cannot be closed
            windows = list(where.values()).count(number)
            if windows:
                return ToolResult(success=False, output=None, requires_permission=True, permission_message=(
                    f"Close virtual desktop {number} (open windows on it: {windows}; they move to the desktop next to it)"))
        before, count, shown = virtual_desktops.close(number)
    except virtual_desktops.DesktopError as err:
        return ToolResult(success=False, output=None, error=str(err))
    return _desktops_changed(before, count, shown, count < before, f"Closed desktop {number}.")


def _window_to_move(params: Dict[str, Any]) -> int:
    """The one window that is meant. Raises DesktopError, never with a title: the other windows are nobody's business."""
    windows = _open_windows()
    wanted, hwnd = str(params.get("title") or "").strip().lower(), params.get("hwnd")
    if hwnd in (None, "") and not wanted:
        raise virtual_desktops.DesktopError("move_window_to_desktop needs the title of the window, or a part of it.")
    shown, _, where = virtual_desktops.locate([h for h, _ in windows])
    here = [(h, t.lower()) for h, t in windows if where.get(h) == shown]
    elsewhere = [(h, t.lower()) for h, t in windows if where.get(h) != shown and (h in where or not _is_cloaked(h))]  # not the suspended apps
    if hwnd not in (None, ""):
        found = [h for h, _ in here + elsewhere if str(h) == str(hwnd).strip().removesuffix(".0")]
    else:
        found = next(filter(None, ([h for h, t in group if same(t)] for group in (here, elsewhere)
                                   for same in (wanted.__eq__, lambda t: wanted in t))), [])
    if not found:
        raise virtual_desktops.DesktopError("Not moved: no open window matches.")
    titles = dict(here)
    if len(found) > 1 or list(titles.values()).count(titles.get(found[0])) > 1:
        raise virtual_desktops.DesktopError("Refused: more than one open window matches, or has the same title. Nothing was moved. "
                                            "Ask the user for more of the title; windows with the same title cannot be told apart.")
    return found[0]


def handle_move_window_to_desktop(params: Dict[str, Any]) -> ToolResult:
    """Move a window of the shown desktop to another one. Done only when Windows says that the window is there."""
    number = _desktop_number(params)
    if number is None:
        return ToolResult(success=False, output=None, error="move_window_to_desktop needs the number of the desktop, for example 2.")
    try:
        hwnd = _window_to_move(params)
        done, shown, count = task_view.move(hwnd, number)
    except virtual_desktops.DesktopError as err:
        return ToolResult(success=False, output=None, error=str(err))
    out = {"hwnd": hwnd, "desktop": shown, "desktop_count": count, "verified": done}
    if not done:
        return ToolResult(success=False, output=out, error=(
            f"Not confirmed: Windows does not say that the window is on desktop {number} now. Do not try again, tell the user."))
    out["message"] = f"The window is on desktop {number} of {count} now. Desktop {shown} is shown."
    return ToolResult(success=True, output=out)


def _window_pid(hwnd: int) -> int:
    import win32process
    return win32process.GetWindowThreadProcessId(hwnd)[1]


def _is_host_window(hwnd: int, title: str) -> bool:
    """Window that hosts Ultron: its console, the foreground window, or one titled with the workspace name."""
    import ctypes
    import win32gui
    workspace = os.path.basename(os.getcwd()).lower()
    return (hwnd in (ctypes.windll.kernel32.GetConsoleWindow(), win32gui.GetForegroundWindow())
            or bool(workspace and workspace in title.lower()))


def _protected_window(hwnd: int) -> str:
    """Refusal text if the window belongs to a system-critical process or Ultron itself ("" otherwise).

    An ancestor process (e.g. Code.exe) with several windows may lose unrelated siblings, never its host window.
    """
    try:
        import psutil
        pid = _window_pid(hwnd)
        name = psutil.Process(pid).name()
        # A File Explorer window is closed via WM_CLOSE harmlessly; only app_close kills explorer.exe itself.
        reason = protected_process_reason(name, pid, allow_explorer=True)
        by_name = protected_process_reason(name, None, allow_explorer=True)
        if not reason or by_name or pid == os.getpid():
            return reason
        owned = [(h, t) for h, t in _visible_windows() if _window_pid(h) == pid]
        title = next((t for h, t in owned if h == hwnd), "")
        if len(owned) <= 1 or _is_host_window(hwnd, title):
            return reason
        return ""
    except Exception as e:
        logger.debug("window owner lookup failed: %s", e)
        return ""


def handle_window_close(params: Dict[str, Any], approved: bool = False) -> ToolResult:
    """Close ONE window (WM_CLOSE) by title substring or hwnd; sibling windows/processes stay open."""
    title = str(params.get("title") or "").strip()
    hwnd = params.get("hwnd")
    if not title and hwnd is None:
        return ToolResult(success=False, output=None, error="Provide a window title substring or hwnd")
    try:
        import win32con
        import win32gui
        wins = _visible_windows()
        if hwnd is not None:
            matches = [(h, t) for h, t in wins if h == int(hwnd)]
        else:
            matches = [(h, t) for h, t in wins if title.lower() in t.lower()]
        if not matches:
            return ToolResult(success=False, output=None, error=f"No open window matches '{title or hwnd}'; nothing was closed")
        if len(matches) > 1:  # never guess which one to close
            listing = "; ".join(f"{h}: {t}" for h, t in matches[:5])
            return ToolResult(success=False, output=None,
                              error=f"{len(matches)} windows match '{title}' ({listing}). Retry with a more specific title or the hwnd")
        h, t = matches[0]
        refusal = _protected_window(h)
        if refusal:
            return ToolResult(success=False, output=None, error=refusal)
        win32gui.PostMessage(h, win32con.WM_CLOSE, 0, 0)
        time.sleep(0.25)
        closed = h not in {x for x, _ in _visible_windows()}
        msg = (f"Closed window '{t}' (verified)." if closed else
               f"Sent close to '{t}' but it is still open (maybe a save prompt). Do not assume it closed.")
        return ToolResult(success=True, output={"hwnd": h, "window_title": t, "closed": closed, "message": msg})
    except Exception as e:
        return ToolResult(success=False, output=None, error=str(e))


def _swap_split_windows() -> ToolResult:
    """Swap the left-half and right-half windows in one call."""
    import ctypes
    import win32gui
    geo.ensure_dpi_aware()
    half = ctypes.windll.user32.GetSystemMetrics(0) // 2
    left = right = None
    for hwnd, title in _visible_windows():  # z-order: first hit is the topmost
        if win32gui.IsIconic(hwnd):
            continue
        l, _t, r, _b = win32gui.GetWindowRect(hwnd)
        if left is None and abs(l) <= 16 and abs((r - l) - half) <= 40:
            left = (hwnd, title)
        elif right is None and abs(l - half) <= 16 and abs((r - l) - half) <= 40:
            right = (hwnd, title)
    if not (left and right):
        return ToolResult(success=False, output=None, error="Could not find two windows snapped to the left and right halves")
    to_left, to_right = ([s[k] for k in ("x", "y", "width", "height")] for s in (_window_state(left[0]), _window_state(right[0])))
    failed = [r.error for r in (_place_window(*left, *to_right), _place_window(*right, *to_left)) if not r.success]
    if failed:
        return ToolResult(success=False, output=None, error=" ".join(failed))
    return ToolResult(success=True, output={
        "window_title": f"{left[1]} <-> {right[1]}", "position": "swap",
        "message": f"✅ تم تبديل مكان النافذتين: '{left[1]}' و '{right[1]}'"})


def _moved(res: ToolResult, position: str, message: str) -> ToolResult:
    """Name the preset in a verified placement; ``message`` only when the window really moved."""
    res.output["position"] = position
    if res.success:
        res.output["message"] = message if res.output["changed"] else f"نافذة '{res.output['window_title']}' في هذا الموضع أصلا، ولم يتغير شيء."
    return res


def _move_application_window(params: Dict[str, Any]) -> ToolResult:
    """Move, snap, maximize, or minimize an open application window on the screen."""
    window_query = str(params.get("window_query", "")).strip()
    position = str(params.get("position", "right")).strip().lower()

    if position == "swap":  # both split windows exchange sides in one call
        try:
            return _swap_split_windows()
        except Exception as e:
            return ToolResult(success=False, output=None, error=f"Failed to swap windows: {e}")

    command = parse_move_command(window_query)
    if command:  # never search for a window titled with the whole sentence
        window_query, position, _kind = command

    if not window_query:
        return ToolResult(
            success=False,
            output=None,
            error="Window query is required (e.g. 'omniroute', 'brave', 'chrome', 'vscode', or 'المتصفح')"
        )

    try:
        import win32gui

        found = find_matching_window(window_query)
        if not found:
            return ToolResult(
                success=False,
                output={"window_query": window_query},
                error=f"Could not find any open visible window matching '{window_query}'"
            )

        hwnd, title = found

        # Usable area of the window's own monitor, excluding the taskbar
        area_x, area_y, right, bottom = _work_area(hwnd)
        screen_w, work_h = right - area_x, bottom - area_y

        pos_norm = position.replace(" ", "_").replace("-", "_")

        # Minimize
        if pos_norm in ("minimize", "تصغير", "اخفاء", "صغر"):
            return _moved(_show_window(hwnd, title, "minimized"), "minimize", f"✅ تم تصغير نافذة '{title}' إلى شريط المهام.")

        # Maximize
        if pos_norm in ("maximize", "تكبير", "كامل_الشاشة", "ملء_الشاشة", "كبر"):
            res = _moved(_show_window(hwnd, title, "maximized"), "maximize", f"✅ تم تكبير نافذة '{title}' على كامل الشاشة.")
            try:
                win32gui.SetForegroundWindow(hwnd)
            except Exception:
                logger.debug("_move_application_window: ignored error", exc_info=True)
            return res

        # Compute position coordinates
        if pos_norm in ("right", "يمين", "اليمين", "لليمين", "في_يمين_الشاشة", "يمين_الشاشة"):
            x = screen_w // 2
            y = 0
            w = screen_w // 2
            h = work_h
            pos_ar = "يمين الشاشة"
        elif pos_norm in ("left", "يسار", "اليسار", "لليسار", "شمال", "الشمال", "في_يسار_الشاشة", "يسار_الشاشة"):
            x = 0
            y = 0
            w = screen_w // 2
            h = work_h
            pos_ar = "يسار الشاشة"
        elif pos_norm in ("top", "اعلى", "أعلى", "فوق"):
            x = 0
            y = 0
            w = screen_w
            h = work_h // 2
            pos_ar = "أعلى الشاشة"
        elif pos_norm in ("bottom", "اسفل", "أسفل", "تحت"):
            x = 0
            y = work_h // 2
            w = screen_w
            h = work_h // 2
            pos_ar = "أسفل الشاشة"
        elif pos_norm in ("top_right", "أعلى_اليمين", "اعلى_اليمين"):
            x = screen_w // 2
            y = 0
            w = screen_w // 2
            h = work_h // 2
            pos_ar = "أعلى يمين الشاشة"
        elif pos_norm in ("top_left", "أعلى_اليسار", "اعلى_اليسار"):
            x = 0
            y = 0
            w = screen_w // 2
            h = work_h // 2
            pos_ar = "أعلى يسار الشاشة"
        elif pos_norm in ("bottom_right", "أسفل_اليمين", "اسفل_اليمين"):
            x = screen_w // 2
            y = work_h // 2
            w = screen_w // 2
            h = work_h // 2
            pos_ar = "أسفل يمين الشاشة"
        elif pos_norm in ("bottom_left", "أسفل_اليسار", "اسفل_اليسار"):
            x = 0
            y = work_h // 2
            w = screen_w // 2
            h = work_h // 2
            pos_ar = "أسفل يسار الشاشة"
        else:  # center / middle / default
            w = int(screen_w * 0.7)
            h = int(work_h * 0.7)
            x = (screen_w - w) // 2
            y = (work_h - h) // 2
            pos_ar = "وسط الشاشة"

        res = _moved(_place_window(hwnd, title, area_x + x, area_y + y, w, h), pos_norm,
                     f"✅ تم تحريك نافذة '{title}' إلى {pos_ar} بنجاح!")

        try:
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            logger.debug("_move_application_window: ignored error", exc_info=True)

        return res
    except Exception as e:
        return ToolResult(
            success=False,
            output=None,
            error=f"Failed to move application window: {e}"
        )


_WINDOW_WORDS = re.compile(r"\b(?:window|browser)\b|نافذ[ةه]|متصفح", re.IGNORECASE)


def handle_desktop_icon_position(params: Dict[str, Any]) -> ToolResult:
    """Handle visual positioning of desktop icons on the Windows screen."""
    target = str(params.get("target") or "").strip()
    position = params.get("position", "center")
    command = parse_move_command(target)
    if command:  # the model passed the whole sentence instead of the name
        target, position, _kind = command
    x = params.get("x")
    y = params.get("y")

    if not target:
        return ToolResult(
            success=False,
            output=None,
            error="Target icon/file name is required (e.g. 'her', 'main', 'PlayerMusic', or 'all')"
        )

    try:
        from src.services.desktop_icon_service import get_desktop_icons, position_desktop_icon
        # Only an explicit window word means a window; an icon can be named after an app ("extension chrome").
        if _WINDOW_WORDS.search(target) and not any(ic["name"].lower() == target.lower() for ic in get_desktop_icons()):
            return handle_move_application_window({"window_query": target, "position": position})
        res = position_desktop_icon(target=target, position=position, x=x, y=y)
        if res.get("success"):
            return ToolResult(success=True, output=res)
        return ToolResult(success=False, output=res if res.get("results") else None,
                          error=res.get("error", "Failed to move desktop icon"))
    except Exception as e:
        return ToolResult(success=False, output=None, error=str(e))


# ---------------------------------------------------------------------------
# GUI automation (pyautogui). gui_type / gui_hotkey are DANGEROUS (S4): the handler only
# acts when the executor passes ``approved=True`` out-of-band after the user approved
# the exact arguments. Input is validated *before* asking, so bad calls never prompt.
# ---------------------------------------------------------------------------

GUI_MAX_TYPE_CHARS = 500
GUI_MAX_SCROLL = 1000
GUI_MAX_HOTKEY_KEYS = 4
_GUI_BUTTONS = ("left", "right", "middle")
_GUI_KEY_NAMES = {
    "ctrl", "alt", "shift", "win", "enter", "tab", "esc", "escape", "space", "backspace",
    "delete", "insert", "home", "end", "pageup", "pagedown", "up", "down", "left", "right",
    *(f"f{i}" for i in range(1, 13)),
}
# Punctuation keys (VS Code shortcuts) and their aliases -> the name pyautogui expects.
# shortcut: pyautogui resolves these via VkKeyScan, so the physical key follows the active layout.
_GUI_PUNCT = set("`-=[];',./\\")
_GUI_KEY_ALIASES = {"backtick": "`", "grave": "`", "oem_3": "`", "vk_oem_3": "`", "minus": "-", "equals": "=",
                    "semicolon": ";", "comma": ",", "period": ".", "slash": "/", "backslash": "\\",
                    "quote": "'", "lbracket": "[", "rbracket": "]"}
# Best-effort refusal when the focused window looks like a credential prompt.
_CREDENTIAL_WINDOW = re.compile(
    r"password|passcode|passkey|credential|sign[\s-]?in|log[\s-]?in|windows security|"
    r"كلمة المرور|كلمة السر|تسجيل الدخول",
    re.IGNORECASE,
)


def _load_pyautogui():
    """Import pyautogui with DPI awareness, the fail-safe on (mouse to a screen corner aborts) and a short pause."""
    geo.ensure_dpi_aware()  # before pyautogui reads metrics, so its coordinates are physical pixels
    import pyautogui
    pyautogui.FAILSAFE = True
    pyautogui.PAUSE = 0.1
    return pyautogui


def _foreground_window_title() -> str:
    try:
        import win32gui
        return win32gui.GetWindowText(win32gui.GetForegroundWindow()).strip()
    except Exception as e:
        logger.debug("Could not read foreground window title: %s", e)
        return ""


def _with_foreground(result: ToolResult) -> ToolResult:
    """Add the post-action foreground window title so the model knows the new state."""
    if result.success and isinstance(result.output, dict):
        result.output["foreground_window"] = _foreground_window_title()
    return result


def handle_move_application_window(params: Dict[str, Any]) -> ToolResult:
    """Move, snap, maximize, minimize or swap windows; reports the resulting foreground window."""
    return _with_foreground(_move_application_window(params))


_PASSWORD_PROMPT_ERROR = ("Refused: a Windows password prompt or administrator prompt has the focus. "
                          "Ask the user to complete it themselves.")


def _run_gui(action) -> ToolResult:
    """Run ``action(pyautogui)`` and map pyautogui errors (incl. the fail-safe) to a ToolResult."""
    if foreground_is_password_prompt():
        return ToolResult(success=False, output=None, error=_PASSWORD_PROMPT_ERROR)
    try:
        return action(_load_pyautogui())
    except Exception as e:  # pyautogui.FailSafeException is matched by name (also works with mocks)
        if type(e).__name__ == "FailSafeException":
            return ToolResult(success=False, output=None,
                              error="GUI action aborted by the pyautogui fail-safe (mouse in a screen corner).")
        logger.warning("GUI automation failed: %s", e)
        return ToolResult(success=False, output=None, error=f"GUI action failed: {e}")


def handle_gui_click(params: Dict[str, Any]) -> ToolResult:
    """Click at x, y. After a capture, x and y are pixels of that screenshot and are scaled to the screen."""
    try:
        x, y = int(params.get("x")), int(params.get("y"))
        clicks = int(params.get("clicks", 1) or 1)
    except (TypeError, ValueError):
        return ToolResult(success=False, output=None, error="gui_click needs integer x and y (and integer clicks).")
    button = str(params.get("button", "left") or "left").lower()
    if button not in _GUI_BUTTONS:
        return ToolResult(success=False, output=None, error=f"button must be one of {', '.join(_GUI_BUTTONS)}.")
    if not 1 <= clicks <= 3:
        return ToolResult(success=False, output=None, error="clicks must be 1, 2 or 3.")
    if x < 0 or y < 0:
        return ToolResult(success=False, output=None, error="x and y must be non-negative coordinates.")

    def _do(pg):
        width, height = pg.size()
        sx, sy = geo.map_to_screen(x, y, (width, height))
        if sx < 0 or sy < 0 or sx >= width or sy >= height:
            img = geo.last_screenshot_size()
            bounds = (f" Use coordinates inside the last screenshot: x 0-{img[0] - 1}, y 0-{img[1] - 1}."
                      if img else "")
            return ToolResult(success=False, output=None,
                              error=f"({x}, {y}) is outside the {width}x{height} screen.{bounds}")
        pg.click(x=sx, y=sy, button=button, clicks=clicks)
        where = f"({sx}, {sy})" if (sx, sy) == (x, y) else f"({sx}, {sy}) (from screenshot point ({x}, {y}))"
        return ToolResult(success=True, output={"message": f"Clicked {button} x{clicks} at {where}."})

    return _run_gui(_do)


def handle_screen_find(params: Dict[str, Any]) -> ToolResult:
    """Where a text or control is in the active window, read on this PC. Never clicks; the picture OCR needs stays in memory."""
    text = str(params.get("text") or "").strip()
    if not text or len(text) > 100:
        return ToolResult(success=False, output=None, error="screen_find needs the visible text to look for (max 100 characters).")
    if foreground_is_password_prompt():
        return ToolResult(success=False, output=None, error=_PASSWORD_PROMPT_ERROR)
    import win32gui
    screen = geo.screen_size()
    windows = [w for w in _visible_windows() if not win32gui.IsIconic(w[0])]  # front to back, without Ultron's own popups
    if not screen or not windows:
        return ToolResult(success=False, output=None, error="There is no open window to search.")
    front = win32gui.GetForegroundWindow()
    hwnd, title = next((w for w in windows if w[0] == front), windows[0])
    layer, matches, covered = screen_find.find(text, hwnd, screen)
    out: Dict[str, Any] = {"found": bool(matches), "layer": layer, "window": redact_secrets(title), "matches": []}
    if not matches:
        hidden = ("It is behind another window: bring this window to the front, then search again. " if covered else "")
        out["message"] = f"Not found in this window. {hidden}Otherwise look at it with capture_and_inspect_screen."
        return ToolResult(success=True, output=out)
    if not geo.last_screenshot_size():  # count in the pixels of a look from the start: a look before the click changes nothing then
        geo.record_screenshot(screen if screen[0] <= MAX_WIDTH else (MAX_WIDTH, round(screen[1] * MAX_WIDTH / screen[0])))
    for m in matches:
        x, y = geo.map_from_screen(*m.point, screen)
        box = [*geo.map_from_screen(*m.box[:2], screen), *geo.map_from_screen(*m.box[2:], screen)]
        out["matches"].append({"label": redact_secrets(m.label), "type": m.kind, "x": x, "y": y, "box": box})
    out["message"] = "Pass the x and y of the right match to gui_click as they are."
    return ToolResult(success=True, output=out)


def handle_gui_type(params: Dict[str, Any], approved: bool = False) -> ToolResult:
    text = params.get("text")
    press_enter = params.get("press_enter", False)
    if isinstance(press_enter, str):
        press_enter = press_enter.lower() in ("true", "1", "yes")
    if not isinstance(text, str) or not text:
        return ToolResult(success=False, output=None, error="gui_type needs non-empty text.")
    if len(text) > GUI_MAX_TYPE_CHARS:
        return ToolResult(success=False, output=None, error=f"Text is too long (max {GUI_MAX_TYPE_CHARS} characters).")
    if not text.isascii():
        return ToolResult(success=False, output=None,
                          error="gui_type only types ASCII; use clipboard_manager 'paste' for other scripts.")
    # Credentials are never typed: refuse secret-looking text and credential-looking windows.
    if redact_secrets(text) != text:
        return ToolResult(success=False, output=None, error="Refusing to type what looks like a secret or API key.")
    title = _foreground_window_title()
    if title and _CREDENTIAL_WINDOW.search(title):
        return ToolResult(success=False, output=None,
                          error=f"Refusing to type: the focused window ('{title}') looks like a sign-in or password prompt. "
                                "Ask the user to enter credentials themselves.")

    if not approved and needs_approval_gui_type(text, bool(press_enter), title):
        return ToolResult(success=False, output=None, requires_permission=True, is_dangerous=True,
                          permission_message=f"Type and run a command line in '{title or 'the focused window'}'")

    def _do(pg):
        pg.write(text, interval=0.02)
        if press_enter:
            pg.press("enter")
        return ToolResult(success=True, output={"message": f"Typed {len(text)} characters."})

    return _run_gui(_do)


def handle_gui_hotkey(params: Dict[str, Any], approved: bool = False) -> ToolResult:
    keys = params.get("keys")
    if isinstance(keys, str):
        keys = [k for k in re.split(r"\+|\s+", keys) if k]
    if not isinstance(keys, (list, tuple)) or not keys or not all(isinstance(k, str) for k in keys):
        return ToolResult(success=False, output=None, error='gui_hotkey needs a list of keys, e.g. ["ctrl", "c"].')
    keys = [_GUI_KEY_ALIASES.get(k.strip().lower(), k.strip().lower()) for k in keys]
    if len(keys) > GUI_MAX_HOTKEY_KEYS:
        return ToolResult(success=False, output=None, error=f"At most {GUI_MAX_HOTKEY_KEYS} keys per hotkey.")
    bad = [k for k in keys if not (k in _GUI_KEY_NAMES or (len(k) == 1 and k.isascii() and (k.isalnum() or k in _GUI_PUNCT)))]
    if bad:
        return ToolResult(success=False, output=None, error=f"Unsupported key(s): {', '.join(bad)}.")

    if not approved and needs_approval_gui_hotkey(keys, _foreground_window_title()):
        return ToolResult(success=False, output=None, requires_permission=True, is_dangerous=True,
                          permission_message=f"Press {'+'.join(keys)} (opens the Run box or admin menu, closes a virtual desktop, or submits a shell line)")

    def _do(pg):
        pg.hotkey(*keys)
        time.sleep(0.15)  # let the target app react before reading the foreground title
        return _with_foreground(ToolResult(success=True, output={"message": f"Pressed {'+'.join(keys)}."}))

    return _run_gui(_do)


def handle_gui_scroll(params: Dict[str, Any]) -> ToolResult:
    try:
        amount = int(params.get("amount"))
    except (TypeError, ValueError):
        return ToolResult(success=False, output=None, error="gui_scroll needs an integer amount.")
    if amount == 0 or abs(amount) > GUI_MAX_SCROLL:
        return ToolResult(success=False, output=None, error=f"amount must be non-zero and within ±{GUI_MAX_SCROLL}.")

    def _do(pg):
        pg.scroll(amount)
        return ToolResult(success=True, output={"message": f"Scrolled by {amount}."})

    return _run_gui(_do)


# === Windows Clipboard Manager ===

_CLIPBOARD_HISTORY: List[str] = []
_SECRET_CLIP_UNTIL = 0.0  # monotonic deadline while a revealed secret (Wi-Fi password) sits on the clipboard


def mark_clipboard_secret(seconds: float) -> None:
    """A secret was just copied: clipboard reads stay masked for ``seconds`` (S6, audit M-9)."""
    global _SECRET_CLIP_UNTIL
    _SECRET_CLIP_UNTIL = time.monotonic() + seconds


def _clip_is_secret(text: str) -> bool:
    import src.agent.memory_store as memory_store
    return time.monotonic() < _SECRET_CLIP_UNTIL or memory_store.looks_secret(text)


def _masked_clip(action: str, text: str) -> ToolResult:
    """Clipboard read result that never carries the secret (it would reach the model, TTS, Telegram, history)."""
    return ToolResult(success=True, output={
        "action": action, "length": len(text), "masked": True,
        "message": f"📋 The clipboard holds {len(text)} characters that look secret; not shown."})


def _record_clipboard_history(text: str) -> None:
    """Record text entry in clipboard history, keeping up to 20 unique items."""
    global _CLIPBOARD_HISTORY
    if not text or not str(text).strip():
        return
    clean = str(text).strip()
    if clean in _CLIPBOARD_HISTORY:
        _CLIPBOARD_HISTORY.remove(clean)
    _CLIPBOARD_HISTORY.insert(0, clean)
    if len(_CLIPBOARD_HISTORY) > 20:
        _CLIPBOARD_HISTORY.pop()


def _clipboard_api():
    """user32/kernel32 with explicit 64-bit-safe signatures (default ctypes ints truncate handles)."""
    import ctypes
    from ctypes import wintypes as w
    u = ctypes.WinDLL("user32", use_last_error=True)
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    u.OpenClipboard.argtypes, u.OpenClipboard.restype = [w.HWND], w.BOOL
    u.CloseClipboard.restype = w.BOOL
    u.EmptyClipboard.restype = w.BOOL
    u.GetClipboardData.argtypes, u.GetClipboardData.restype = [w.UINT], w.HANDLE
    u.SetClipboardData.argtypes, u.SetClipboardData.restype = [w.UINT, w.HANDLE], w.HANDLE
    k.GlobalAlloc.argtypes, k.GlobalAlloc.restype = [w.UINT, ctypes.c_size_t], w.HGLOBAL
    k.GlobalFree.argtypes, k.GlobalFree.restype = [w.HGLOBAL], w.HGLOBAL
    k.GlobalLock.argtypes, k.GlobalLock.restype = [w.HGLOBAL], ctypes.c_void_p
    k.GlobalUnlock.argtypes, k.GlobalUnlock.restype = [w.HGLOBAL], w.BOOL
    return u, k


def _open_clipboard(u) -> bool:
    import time
    for _ in range(10):  # another process may hold it briefly
        if u.OpenClipboard(None):
            return True
        time.sleep(0.05)
    return False


def _get_clipboard_unicode() -> str:
    """Read Unicode text from the Windows clipboard ("" if none or on any failure)."""
    try:
        import ctypes
        u, k = _clipboard_api()
        if not _open_clipboard(u):
            return ""
        try:
            handle = u.GetClipboardData(13)  # CF_UNICODETEXT
            if not handle:
                return ""
            ptr = k.GlobalLock(handle)
            if not ptr:
                return ""
            try:
                return ctypes.wstring_at(ptr)
            finally:
                k.GlobalUnlock(handle)
        finally:
            u.CloseClipboard()
    except Exception as err:
        logger.debug("clipboard read failed: %s", err)
        return ""


def _set_clipboard_unicode(text: str) -> bool:
    """Set the Windows clipboard to Unicode text via ctypes (pywin32 SetClipboardData crashed natively)."""
    try:
        import ctypes
        u, k = _clipboard_api()
        data = (str(text) + "\0").encode("utf-16-le")
        if not _open_clipboard(u):
            return False
        try:
            u.EmptyClipboard()
            handle = k.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
            if not handle:
                return False
            ptr = k.GlobalLock(handle)
            if not ptr:
                k.GlobalFree(handle)
                return False
            ctypes.memmove(ptr, data, len(data))
            k.GlobalUnlock(handle)
            if not u.SetClipboardData(13, handle):  # CF_UNICODETEXT
                k.GlobalFree(handle)  # on success the system owns the memory
                return False
            return True
        finally:
            u.CloseClipboard()
    except Exception as err:
        logger.debug("clipboard write failed: %s", err)
        return False


def _simulate_keybd(vk_key: int, ctrl: bool = False) -> None:
    """Simulate key press with optional Ctrl modifier using ctypes."""
    import ctypes
    user32 = ctypes.windll.user32
    VK_CONTROL = 0x11
    KEYEVENTF_KEYUP = 0x0002

    if ctrl:
        user32.keybd_event(VK_CONTROL, 0, 0, 0)
    user32.keybd_event(vk_key, 0, 0, 0)
    import time
    time.sleep(0.04)
    user32.keybd_event(vk_key, 0, KEYEVENTF_KEYUP, 0)
    if ctrl:
        user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)


def handle_clipboard_manager(params: Dict[str, Any], approved: bool = False) -> ToolResult:
    """Manage Windows clipboard: read, write, paste, copy selected, history, or clear."""
    action = str(params.get("action", "get")).strip().lower()
    text = str(params.get("text", ""))
    index = int(params.get("index", 0))

    import time
    global _CLIPBOARD_HISTORY

    # 1. Clear clipboard
    if action in ("clear", "empty", "مسح", "تفريغ"):
        try:
            import win32clipboard
            win32clipboard.OpenClipboard()
            try:
                win32clipboard.EmptyClipboard()
            finally:
                win32clipboard.CloseClipboard()
            return ToolResult(
                success=True,
                output={"action": "clear", "message": "✅ تم تفريغ الحافظة بنجاح."}
            )
        except Exception as e:
            return ToolResult(success=False, output=None, error=f"Failed to clear clipboard: {e}")

    # 2. Get / Read clipboard
    if action in ("get", "read", "قراءة", "عرض", "الحافظة"):
        clip_text = _get_clipboard_unicode()
        if clip_text and _clip_is_secret(clip_text):
            return _masked_clip("get", clip_text)
        if clip_text:
            _record_clipboard_history(clip_text)
            preview = clip_text[:200] + "..." if len(clip_text) > 200 else clip_text
            return ToolResult(
                success=True,
                output={
                    "action": "get",
                    "text": clip_text,
                    "length": len(clip_text),
                    "message": f"📋 محتوى الحافظة: \"{preview}\""
                }
            )
        else:
            return ToolResult(
                success=True,
                output={"action": "get", "text": "", "message": "📋 الحافظة فارغة حالياً."}
            )

    # 3. Set / Copy text into clipboard
    if action in ("set", "copy", "نسخ", "وضع"):
        if not text:
            return ToolResult(success=False, output=None, error="Parameter 'text' is required for action 'set'")
        ok = _set_clipboard_unicode(text)
        if ok:
            _record_clipboard_history(text)
            preview = text[:150] + "..." if len(text) > 150 else text
            return ToolResult(
                success=True,
                output={
                    "action": "set",
                    "text": text,
                    "length": len(text),
                    "message": f"✅ تم نسخ النص إلى الحافظة: \"{preview}\""
                }
            )
        else:
            return ToolResult(success=False, output=None, error="Failed to write text to Windows clipboard")

    # 4. Paste into active window
    if action in ("paste", "لصق", "الصق"):
        if foreground_is_password_prompt():
            return ToolResult(success=False, output=None, error=_PASSWORD_PROMPT_ERROR)
        if not approved and foreground_is_shell(_foreground_window_title()):  # A-4: a paste submits a command line
            return ToolResult(success=False, output=None, requires_permission=True, is_dangerous=True,
                              permission_message="Paste into the focused shell window (it can run a command)")
        if text:
            _set_clipboard_unicode(text)
            _record_clipboard_history(text)

        time.sleep(0.15)
        # VK_V = 0x56
        _simulate_keybd(0x56, ctrl=True)
        return ToolResult(
            success=True,
            output={"action": "paste", "message": "✅ تم لصق النص في النافذة النشطة بنجاح."}
        )

    # 5. Copy selected text from foreground window
    if action in ("copy_selected", "نسخ_المحدد", "نسخ_المحدد_حاليا"):
        # VK_C = 0x43
        _simulate_keybd(0x43, ctrl=True)
        time.sleep(0.15)
        new_text = _get_clipboard_unicode()
        if new_text and _clip_is_secret(new_text):
            return _masked_clip("copy_selected", new_text)
        if new_text:
            _record_clipboard_history(new_text)
            preview = new_text[:150] + "..." if len(new_text) > 150 else new_text
            return ToolResult(
                success=True,
                output={
                    "action": "copy_selected",
                    "text": new_text,
                    "length": len(new_text),
                    "message": f"✅ تم نسخ النص المحدد: \"{preview}\""
                }
            )
        else:
            return ToolResult(
                success=True,
                output={"action": "copy_selected", "text": "", "message": "⚠️ لم يتم العثور على نص محدد للنسخ."}
            )

    # 6. Clipboard History
    if action in ("history", "سجل", "سجل_الحافظة", "تاريخ"):
        if index > 0 and index <= len(_CLIPBOARD_HISTORY):
            item_to_restore = _CLIPBOARD_HISTORY[index - 1]
            _set_clipboard_unicode(item_to_restore)
            _record_clipboard_history(item_to_restore)
            if _clip_is_secret(item_to_restore):
                return _masked_clip("history_restore", item_to_restore)
            preview = item_to_restore[:150] + "..." if len(item_to_restore) > 150 else item_to_restore
            return ToolResult(
                success=True,
                output={
                    "action": "history_restore",
                    "restored_index": index,
                    "text": item_to_restore,
                    "message": f"✅ تم استعادة العنصر رقم {index} إلى الحافظة: \"{preview}\""
                }
            )
        else:
            if not _CLIPBOARD_HISTORY:
                return ToolResult(
                    success=True,
                    output={"action": "history", "items": [], "message": "📋 سجل الحافظة فارغ حالياً."}
                )

            shown = [f"[hidden: {len(item)} characters]" if _clip_is_secret(item) else item
                     for item in _CLIPBOARD_HISTORY]
            formatted_history = [
                f"{i + 1}. {item[:80]}..." if len(item) > 80 else f"{i + 1}. {item}"
                for i, item in enumerate(shown)
            ]
            return ToolResult(
                success=True,
                output={
                    "action": "history",
                    "count": len(_CLIPBOARD_HISTORY),
                    "items": shown,
                    "message": "📋 سجل الحافظة:\n" + "\n".join(formatted_history)
                }
            )

    return ToolResult(success=False, output=None, error=f"Unknown clipboard action: {action}")
