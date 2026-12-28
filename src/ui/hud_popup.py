"""Child process that hosts the real web HUD in a frameless Edge WebView2 window (pywebview).

pywebview needs its own main-thread GUI loop, so it cannot share a process with the Qt island.
The island sends one JSON command per stdin line (``show`` with a physical-pixel rect, ``hide``,
``quit``); this process answers ``shown`` on stdout once the window is up, and ``hidden`` when the
user dismissed it (Esc / click away).
The HUD token arrives in the environment (never argv, never logged) and is only ever put in the
URL fragment, which the browser does not send to the server.
"""
import ctypes
import json
import os
import sys
import threading
import time

from src.config.log import get_logger

logger = get_logger(__name__)

LOAD_WAIT_S = 5  # open anyway if the page is slower than this
BACKGROUND = "#050507"  # --bg-core in ui/style.css
GRACE_S = 0.4  # ignore the blur that can arrive while the window is still taking focus
DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_ROUND = 33, 2
GWL_EXSTYLE, WS_EX_TOOLWINDOW, WS_EX_APPWINDOW = -20, 0x80, 0x40000
SW_SHOW, HWND_TOPMOST, SWP_SHOWWINDOW = 5, -1, 0x40
SWP_FLAGS = 0x1 | 0x2 | 0x4 | 0x10 | 0x20  # NOSIZE | NOMOVE | NOZORDER | NOACTIVATE | FRAMECHANGED
_DISMISS_JS = """
(function () {
  if (window.__ultronDismiss) return;
  window.__ultronDismiss = true;
  var hide = function () { if (window.pywebview) window.pywebview.api.dismiss(); };
  window.addEventListener('keydown', function (e) { if (e.key === 'Escape') hide(); });
  window.addEventListener('blur', hide);
})();
"""


def hud_url() -> str:
    port = int(os.environ.get("ALTRON_HUD_PORT") or 5000)
    return f"http://127.0.0.1:{port}/#token={os.environ.get('ALTRON_HUD_TOKEN', '')}"


class _Api:
    def __init__(self):
        self.window = None
        self.shown_at = 0.0
        self.quitting = False  # only the parent's quit command may really close the window
        self.visible, self.watcher = False, None

    def dismiss(self):
        if time.monotonic() - self.shown_at > GRACE_S:
            hide(self)


class _PageApi:
    """What the page may call. pywebview walks every public attribute of this object, recursively, on a worker
    thread; reaching the window (a live .NET form) from there deadlocks the GUI thread, so the state stays private."""

    def __init__(self, api: _Api):
        self._api = api

    def dismiss(self):
        self._api.dismiss()


def tell_page(api: _Api, hidden: bool) -> None:
    """WebView2 never notices that its window was hidden (document.hidden stays false), so the page would keep
    animating. BeginInvoke only queues the script: safe from any thread, the GUI thread included."""
    script = f"window.ultronHidden = {str(hidden).lower()}; document.dispatchEvent(new Event('visibilitychange'));"
    try:
        from System import Action
        form = api.window.native

        def run():
            form.browser.webview.CoreWebView2.ExecuteScriptAsync(script)
        form.BeginInvoke(Action(run))
    except Exception as err:  # only costs the animation pause
        logger.debug("Could not tell the page it is %s: %s", "hidden" if hidden else "shown", err)


def hide(api: _Api) -> None:
    api.visible = False  # stops the outside-click watcher
    api.window.hide()
    tell_page(api, hidden=True)
    print(json.dumps({"event": "hidden"}), flush=True)


VK_LBUTTON, VK_RBUTTON, GA_ROOT, GW_OWNER = 0x01, 0x02, 2, 4
POLL_S, CLICK_GRACE_S = 0.03, 0.25


def point_in(pt, rect) -> bool:
    return bool(rect) and rect[0] <= pt[0] < rect[0] + rect[2] and rect[1] <= pt[1] < rect[1] + rect[3]


class OutsideClickWatcher:
    """Polls the real mouse/foreground state so dismissal works even when Windows blocks SetForegroundWindow."""

    def __init__(self, user32, hwnd: int, island_rect=None, island_hwnd: int = 0, now=time.monotonic):
        self.u, self.hwnd, self.island_rect, self.island_hwnd, self.now = user32, hwnd, island_rect, island_hwnd, now
        self.t0 = now()
        self.was_down = self._down()
        self.had_focus = False  # Windows may refuse the foreground to a tool window: only a lost focus counts

    def _down(self) -> bool:
        """Held now (0x8000), or pressed since the last poll (1): a touchpad tap is over before the next one."""
        return any(self.u.GetAsyncKeyState(vk) & 0x8001 for vk in (VK_LBUTTON, VK_RBUTTON))

    def _cursor(self):
        from ctypes import wintypes
        p = wintypes.POINT()
        self.u.GetCursorPos(ctypes.byref(p))
        return p.x, p.y

    def _rect(self, hwnd):
        """Physical screen pixels, same space as GetCursorPos (never Qt's logical coordinates)."""
        from ctypes import wintypes
        r = wintypes.RECT()
        if not hwnd or not self.u.GetWindowRect(hwnd, ctypes.byref(r)):
            return None
        return r.left, r.top, r.right - r.left, r.bottom - r.top

    def _popup_rect(self):
        return self._rect(self.hwnd)

    def should_dismiss(self) -> bool:
        down = self._down()
        pressed, self.was_down = down and not self.was_down, down  # fresh press only: the opening click may still be held
        if pressed:
            if self.now() - self.t0 < CLICK_GRACE_S:
                return False
            pt = self._cursor()
            island = self._rect(self.island_hwnd) or self.island_rect
            return not point_in(pt, self._popup_rect()) and not point_in(pt, island)
        fg = self.u.GetForegroundWindow()
        if not fg:
            return False
        root = self.u.GetAncestor(fg, GA_ROOT)
        if root == self.hwnd or self.u.GetWindow(root, GW_OWNER) == self.hwnd:
            self.had_focus = True
            return False
        return self.had_focus and root != self.island_hwnd

    def run(self, api: "_Api") -> None:
        while api.visible and api.watcher is self:
            if self.should_dismiss():
                hide(api)
                return
            time.sleep(POLL_S)


def hide_from_taskbar(hwnd: int, user32=None) -> None:
    """Tool-window style: no taskbar button, no Alt+Tab entry (must run before the window is shown)."""
    if user32 is None:
        user32 = ctypes.windll.user32
        user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t  # 64-bit safe return
    style = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
    user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, (style | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW)
    user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, SWP_FLAGS)


def on_closing(api: _Api) -> bool:
    """Alt+F4 / taskbar close hides the popup instead of killing it; returning False cancels the close."""
    if api.quitting:
        return True
    hide(api)
    return False


def _place(api: _Api, x: int, y: int, w: int, h: int, island_rect=None, island_hwnd: int = 0) -> None:
    """Move/size the native form in physical pixels (pywebview's own move() rescales by DPI)."""
    from System import Action
    from System.Drawing import Point, Size
    form = api.window.native

    def go():
        form.Location, form.Size = Point(x, y), Size(w, h)
    # A hidden pywebview form has no handle yet and Invoke would raise: set bounds directly, show() creates it.
    form.Invoke(Action(go)) if form.IsHandleCreated else go()
    api.window.show()
    for _ in range(50):
        if form.IsHandleCreated:
            break
        time.sleep(0.04)
    api.shown_at = time.monotonic()
    hwnd = int(form.Handle.ToInt64())
    try:
        hide_from_taskbar(hwnd)
    except (OSError, AttributeError, ValueError) as err:
        logger.debug("Taskbar hiding not applied: %s", err)

    def focus():
        form.TopMost = True
        form.Activate()
    form.Invoke(Action(focus))
    try:
        user32 = ctypes.windll.user32
        user32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p] + [ctypes.c_int] * 5
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.ShowWindow(hwnd, SW_SHOW)
        user32.SetWindowPos(hwnd, HWND_TOPMOST, x, y, w, h, SWP_SHOWWINDOW)  # visible, on top, exact physical rect
        user32.SetForegroundWindow(hwnd)  # best effort: the watcher no longer depends on getting it
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE,
                                                   ctypes.byref(ctypes.c_int(DWMWCP_ROUND)), 4)
    except (OSError, AttributeError, ValueError) as err:  # Windows 10: square corners
        logger.debug("DWM rounding/foreground not applied: %s", err)
    try:
        user32 = ctypes.windll.user32
        user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        user32.GetCursorPos.argtypes = [ctypes.c_void_p]
        user32.GetForegroundWindow.restype = user32.GetAncestor.restype = user32.GetWindow.restype = ctypes.c_void_p
        user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        user32.GetWindow.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        api.visible = True
        api.watcher = OutsideClickWatcher(user32, hwnd, island_rect, island_hwnd)
        threading.Thread(target=api.watcher.run, args=(api,), daemon=True).start()
    except (OSError, AttributeError, ValueError) as err:
        logger.debug("Outside-click watcher not started: %s", err)


def _serve(api: _Api) -> None:
    for _ in range(300):  # a click during startup waits for the native form (never signalled while hidden)
        if getattr(api.window, "native", None) is not None:
            break
        time.sleep(0.1)
    api.window.events.loaded.wait(LOAD_WAIT_S)  # first open only: never show a blank window
    for line in sys.stdin:  # EOF means the island died
        try:
            msg = json.loads(line)
            if msg["cmd"] == "show":
                _place(api, int(msg["x"]), int(msg["y"]), int(msg["w"]), int(msg["h"]),
                       msg.get("island_rect"), int(msg.get("island_hwnd") or 0))
                tell_page(api, hidden=False)
                print(json.dumps({"event": "shown"}), flush=True)
            elif msg["cmd"] == "hide":
                api.visible = False
                api.window.hide()
                tell_page(api, hidden=True)
            elif msg["cmd"] == "quit":
                api.quitting = True
                break
        except Exception as err:  # keep serving: one bad command must not kill the popup
            logger.warning("Popup command failed: %s: %s", type(err).__name__, err)
    api.quitting = True  # stdin EOF (island died) also means a real exit
    api.window.destroy()


def run_popup() -> int:
    from src.config.log import setup_logging
    setup_logging()
    import webview
    api = _Api()
    api.window = webview.create_window("Ultron", hud_url(), js_api=_PageApi(api), frameless=True, hidden=True,
                                       on_top=True, easy_drag=False, width=1200, height=720, background_color=BACKGROUND)
    api.window.events.closing += lambda: on_closing(api)
    api.window.events.loaded += lambda: api.window.evaluate_js(_DISMISS_JS)  # re-arm after reloads
    threading.Thread(target=lambda: _serve(api), daemon=True).start()
    webview.start(gui="edgechromium")
    return 0
