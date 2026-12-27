"""Window management, desktop icons, GUI automation (pyautogui) and the clipboard manager."""
from typing import Dict, Any, List, Optional
import os
import time
import platform
import re
from src.config.log import get_logger, redact_secrets
import src.agent.screen_geometry as geo
from src.agent.permissions import foreground_is_password_prompt, foreground_is_shell, needs_approval_gui_hotkey, needs_approval_gui_type, protected_process_reason
from src.agent.local_router import parse_move_command
from src.agent.tools.base import ToolResult

logger = get_logger(__name__)


def handle_window_control(params: Dict[str, Any]) -> ToolResult:
    """Handle window management tool (list, focus, minimize, maximize)."""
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

    valid_actions = ("list", "focus", "minimize", "maximize")
    if action not in valid_actions:
        return ToolResult(
            success=False,
            output=None,
            error=f"Unsupported action: '{action}'. Choose from 'list', 'focus', 'minimize', 'maximize'."
        )

    try:
        import ctypes

        user32 = ctypes.windll.user32

        if action == "list":
            windows = [{"hwnd": h, "title": t} for h, t in _visible_windows()]

            if target_title:
                windows = [w for w in windows if target_title in w["title"].lower()]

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

        SW_MINIMIZE = 6
        SW_MAXIMIZE = 3
        SW_RESTORE = 9

        if action == "focus":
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
        else:
            return ToolResult(
                success=False,
                output=None,
                error=f"Unsupported action: '{action}'. Choose from 'list', 'focus', 'minimize', 'maximize'."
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


def _visible_windows() -> List[tuple]:
    """(hwnd, title) of real, visible, uncloaked, titled top-level user windows in z-order.

    The ONE enumerator behind window list/focus/close/move/find, so they never disagree.
    """
    import win32gui
    out: List[tuple] = []

    def cb(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd):
            return True
        title = win32gui.GetWindowText(hwnd).strip()
        if title and title not in _IGNORED_TITLES and not _is_cloaked(hwnd) and not _is_background_tool_window(hwnd):
            out.append((hwnd, title))
        return True

    win32gui.EnumWindows(cb, None)
    return out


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
    sw = ctypes.windll.user32.GetSystemMetrics(0)
    half, work_h = sw // 2, ctypes.windll.user32.GetSystemMetrics(1) - 40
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
    win32gui.MoveWindow(left[0], half, 0, half, work_h, True)
    win32gui.MoveWindow(right[0], 0, 0, half, work_h, True)
    return ToolResult(success=True, output={
        "window_title": f"{left[1]} <-> {right[1]}", "position": "swap",
        "message": f"✅ تم تبديل مكان النافذتين: '{left[1]}' و '{right[1]}'"})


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
        import win32con
        import ctypes

        found = find_matching_window(window_query)
        if not found:
            return ToolResult(
                success=False,
                output={"window_query": window_query},
                error=f"Could not find any open visible window matching '{window_query}'"
            )

        hwnd, title = found

        # Screen dimensions
        user32 = ctypes.windll.user32
        screen_w = user32.GetSystemMetrics(0)
        screen_h = user32.GetSystemMetrics(1)
        # Usable height excluding taskbar
        work_h = screen_h - 40

        pos_norm = position.replace(" ", "_").replace("-", "_")

        # Minimize
        if pos_norm in ("minimize", "تصغير", "اخفاء", "صغر"):
            win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
            return ToolResult(
                success=True,
                output={
                    "window_title": title,
                    "position": "minimize",
                    "message": f"✅ تم تصغير نافذة '{title}' إلى شريط المهام."
                }
            )

        # Maximize
        if pos_norm in ("maximize", "تكبير", "كامل_الشاشة", "ملء_الشاشة", "كبر"):
            win32gui.ShowWindow(hwnd, win32con.SW_MAXIMIZE)
            try:
                win32gui.SetForegroundWindow(hwnd)
            except Exception:
                logger.debug("_move_application_window: ignored error", exc_info=True)
            return ToolResult(
                success=True,
                output={
                    "window_title": title,
                    "position": "maximize",
                    "message": f"✅ تم تكبير نافذة '{title}' على كامل الشاشة."
                }
            )

        # Restore window if minimized/maximized before positioning
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)

        # Compute position coordinates
        if pos_norm in ("right", "يمين", "اليمين", "لليمين", "في_يمين_الشاشة", "يمين_الشاشة"):
            x = screen_w // 2
            y = 0
            w = screen_w // 2
            h = work_h
            pos_label = "right side of the screen"
            pos_ar = "يمين الشاشة"
        elif pos_norm in ("left", "يسار", "اليسار", "لليسار", "شمال", "الشمال", "في_يسار_الشاشة", "يسار_الشاشة"):
            x = 0
            y = 0
            w = screen_w // 2
            h = work_h
            pos_label = "left side of the screen"
            pos_ar = "يسار الشاشة"
        elif pos_norm in ("top", "اعلى", "أعلى", "فوق"):
            x = 0
            y = 0
            w = screen_w
            h = work_h // 2
            pos_label = "top half of the screen"
            pos_ar = "أعلى الشاشة"
        elif pos_norm in ("bottom", "اسفل", "أسفل", "تحت"):
            x = 0
            y = work_h // 2
            w = screen_w
            h = work_h // 2
            pos_label = "bottom half of the screen"
            pos_ar = "أسفل الشاشة"
        elif pos_norm in ("top_right", "أعلى_اليمين", "اعلى_اليمين"):
            x = screen_w // 2
            y = 0
            w = screen_w // 2
            h = work_h // 2
            pos_label = "top right corner"
            pos_ar = "أعلى يمين الشاشة"
        elif pos_norm in ("top_left", "أعلى_اليسار", "اعلى_اليسار"):
            x = 0
            y = 0
            w = screen_w // 2
            h = work_h // 2
            pos_label = "top left corner"
            pos_ar = "أعلى يسار الشاشة"
        elif pos_norm in ("bottom_right", "أسفل_اليمين", "اسفل_اليمين"):
            x = screen_w // 2
            y = work_h // 2
            w = screen_w // 2
            h = work_h // 2
            pos_label = "bottom right corner"
            pos_ar = "أسفل يمين الشاشة"
        elif pos_norm in ("bottom_left", "أسفل_اليسار", "اسفل_اليسار"):
            x = 0
            y = work_h // 2
            w = screen_w // 2
            h = work_h // 2
            pos_label = "bottom left corner"
            pos_ar = "أسفل يسار الشاشة"
        else:  # center / middle / default
            w = int(screen_w * 0.7)
            h = int(screen_h * 0.7)
            x = (screen_w - w) // 2
            y = (work_h - h) // 2
            pos_label = "center of the screen"
            pos_ar = "وسط الشاشة"

        win32gui.MoveWindow(hwnd, x, y, w, h, True)

        try:
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            logger.debug("_move_application_window: ignored error", exc_info=True)

        return ToolResult(
            success=True,
            output={
                "window_title": title,
                "position": pos_norm,
                "coordinates": {"x": x, "y": y, "width": w, "height": h},
                "message": f"✅ تم تحريك نافذة '{title}' إلى {pos_ar} بنجاح!"
            }
        )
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
                          permission_message=f"Press {'+'.join(keys)} (opens the Run box or admin menu, or submits a shell line)")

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
