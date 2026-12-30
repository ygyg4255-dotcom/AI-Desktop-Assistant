"""Zero-cost post-execution verifiers: check the real state after a tool reports success.

A verifier gets (tool_input, result) and returns a failure detail string, or None when the
check passes or cannot be made. ``verify_result`` never raises.
"""
import ctypes
import re
import shutil
import sqlite3
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

from src.agent.local_router import _norm
from src.agent.tools.apps import APP_URI_MAP, _process_name
from src.agent.tools.base import ToolResult
from src.agent.tools.files import resolve_user_path
from src.agent.vision import grab_screen
from src.services.battery_monitor import get_battery_monitor
from src.config.log import get_logger

logger = get_logger(__name__)

_READ_TRIES = 4  # a sync client or antivirus can hold a new file for a moment


def _file_write(inp: Dict[str, Any], res: ToolResult) -> Optional[str]:
    path = resolve_user_path(inp.get("path", ""))
    if not path.exists():
        return f"Verification failed: {path} does not exist after the write."
    if not path.is_file():
        return f"Verification failed: {path} is not a file."
    if not isinstance(inp.get("content"), str):
        return None
    want = inp["content"].encode("utf-8")
    for attempt in range(1, _READ_TRIES + 1):
        try:
            got = path.read_bytes()
            break
        except OSError as err:
            logger.debug("read-back %d/%d of %s failed: %s", attempt, _READ_TRIES, path, err)
            if attempt == _READ_TRIES:  # not None: the executor would report the write as verified
                return f"Verification failed: {path} exists but could not be read back to check its content."
            time.sleep(0.25)
    if got == want:
        return None
    if want.startswith(got):
        return f"Verification failed: partial write, {len(got)} of {len(want)} bytes are in {path}."
    return f"Verification failed: the contents of {path} do not match what was written."


def _file_move(inp: Dict[str, Any], res: ToolResult) -> Optional[str]:
    src, dst = resolve_user_path(inp.get("source", "")), resolve_user_path(inp.get("destination", ""))
    told = res.output.get("final_path") if isinstance(res.output, dict) else None
    final = Path(told) if told else (dst / src.name if dst.is_dir() else dst)
    if final == src:
        return None
    if not final.exists():
        return f"Verification failed: {final} does not exist after the move."
    if src.exists():
        return f"Verification failed: partial move, {final} exists but {src} still exists after the move."
    return None


def _file_delete(inp: Dict[str, Any], res: ToolResult) -> Optional[str]:
    path = resolve_user_path(inp.get("path", ""))
    return f"Verification failed: {path} still exists after the delete." if path.exists() else None


def _app_exe(inp: Dict[str, Any]) -> Optional[str]:
    """The PATH executable whose process proves the launch; None for Store/URI apps, whose process name is unknown."""
    name = str(inp.get("app_name") or "").strip()
    return shutil.which(name) if name and name.lower() not in APP_URI_MAP else None


def _app_open(inp: Dict[str, Any], res: ToolResult) -> Optional[str]:
    name, exe = str(inp.get("app_name") or "").strip(), _app_exe(inp)
    if not exe:
        return None  # checked on the screen instead, see needs_screen()
    import psutil
    stem = Path(exe).stem.lower()
    deadline = time.time() + 2.0
    while True:
        if any(stem in (p.info["name"] or "").lower() for p in psutil.process_iter(["name"])):
            return None
        if time.time() >= deadline:
            return f"Verification failed: no running process for '{name}' after launch."
        time.sleep(0.25)


def _app_close(inp: Dict[str, Any], res: ToolResult) -> Optional[str]:
    import psutil
    pid, name = inp.get("pid"), str(inp.get("app_name") or "").strip()
    if not pid and not name:
        return None
    exe = _process_name(name) if name else ""
    deadline = time.time() + 1.5
    while True:
        running = psutil.pid_exists(int(pid)) if pid else any(
            (p.info["name"] or "").lower() == exe for p in psutil.process_iter(["name"]))
        if not running:
            return None
        if time.time() >= deadline:
            closed = res.output.get("count") if isinstance(res.output, dict) else 0
            partial = f"partial close, {closed} process(es) closed but " if closed and not pid else ""
            return f"Verification failed: {partial}'{pid or name}' is still running after close."
        time.sleep(0.25)


def _volume(inp: Dict[str, Any], res: ToolResult) -> Optional[str]:
    # Readback needs pycaw; without it (or on any API mismatch) the check is skipped, not failed.
    if str(inp.get("action")) != "set_volume":
        return None
    try:
        from pycaw.pycaw import AudioUtilities
        level = round(AudioUtilities.GetSpeakers().EndpointVolume.GetMasterVolumeLevelScalar() * 100)
    except Exception as err:
        logger.debug("volume readback unavailable: %s", err)
        return None
    want = int(res.output.get("volume", -1)) if isinstance(res.output, dict) else -1
    return None if abs(level - want) <= 4 else f"Verification failed: volume reads {level}%, expected {want}%."


VERIFIERS: Dict[str, Callable[[Dict[str, Any], ToolResult], Optional[str]]] = {
    "file_write": _file_write,
    "file_move": _file_move,
    "file_delete": _file_delete,
    "app_open": _app_open,
    "app_close": _app_close,
    "system_control": _volume,
}


def verify_result(tool_name: str, tool_input: Dict[str, Any], result: ToolResult) -> Optional[str]:
    check = VERIFIERS.get(tool_name)
    if check is None:
        return None
    try:
        return check(tool_input, result)
    except Exception as err:
        logger.debug("verifier for %s errored: %s", tool_name, err)
        return None


# --- actions that only the screen can confirm ---------------------------------------------------------------
GUI_TOOLS = frozenset({"gui_click", "gui_type", "gui_hotkey", "gui_scroll"})
CHECK_WAITS = (0.3, 0.5, 0.8, 1.2)  # seconds before each look: 2.8 s in all, then nothing changed
# shortcut: any change in the window in front counts, a video in it too, so "changed" is only a hint and the model
# still looks at the picture; compare the area around the click if that hint has to be exact.
_MIN_PIXELS = 40  # a ticked box; a blinking caret is smaller
_WINDOW_PIXELS = 20_000  # a window that opened, not a spinner


def needs_screen(tool_name: str, tool_input: Dict[str, Any]) -> bool:
    """No process, file or window state can tell whether this action worked."""
    return tool_name in GUI_TOOLS or (tool_name == "app_open" and not _app_exe(tool_input))


def _front_window() -> Tuple[int, Optional[Tuple[int, int, int, int]]]:
    """(handle, area in a picture of every monitor) of the window in front; (0, None) when it cannot be read."""
    try:
        import win32api
        import win32gui
        hwnd, r = win32gui.GetForegroundWindow(), wintypes.RECT()
        # 9 = visible frame: GetWindowRect adds a see-through border that shows what moves behind the window
        if ctypes.windll.dwmapi.DwmGetWindowAttribute(wintypes.HWND(hwnd), 9, ctypes.byref(r), ctypes.sizeof(r)):
            return hwnd, None
        x, y = win32api.GetSystemMetrics(76), win32api.GetSystemMetrics(77)  # SM_X/YVIRTUALSCREEN: the picture's corner
        return hwnd, (r.left - x, r.top - y, r.right - x, r.bottom - y)
    except Exception as err:
        logger.debug("front window unavailable: %s", err)
        return 0, None


def look():
    """(picture of every monitor, window in front) now, in memory; None when it cannot be captured (locked, UAC prompt)."""
    try:
        return grab_screen(all_screens=True), _front_window()
    except Exception as err:
        logger.debug("screen check unavailable: %s", err)
        return None


def _changed_pixels(before, after, area) -> int:
    from PIL import ImageChops
    if before.size != after.size:  # the resolution changed
        return after.width * after.height
    return sum(ImageChops.difference(before.crop(area).convert("L"), after.crop(area).convert("L")).histogram()[25:])


def screen_changed(before, tool_name: str) -> Optional[bool]:
    """True once another window is in front or the one in front differs from ``before`` (a ``look()``), False when that never
    happened, None when the screen cannot be captured.

    Only waits and looks: the action itself is never repeated here.
    """
    enough = _WINDOW_PIXELS if tool_name == "app_open" else _MIN_PIXELS
    if before is None:
        return None
    for wait in CHECK_WAITS:
        time.sleep(wait)
        after = look()
        if after is None:
            return None
        (old, (old_front, _)), (new, (front, area)) = before, after
        if front != old_front or _changed_pixels(old, new, area) >= enough:
            return True
    return False


# --- "your battery alert is active" in a reply, checked against the saved alerts --------------------------------
# All patterns read _norm() text: lower case, no tashkeel, أ/إ/آ -> ا and ة -> ه.
# shortcut: word patterns, so an unusual phrasing passes; add it here (and to the test) when one shows up.
_BATTERY = re.compile(r"\bbatter|\bcharg(?:e|ing|er)\b|بطاري|شحن")
_ALERT = re.compile(r"\balerts?\b|\bnotifications?\b|تنبيه|اشعار|انذار")
_ALERT_ON = re.compile(
    r"\b(?:active|activated|confirmed|enabled|armed|running|in place|working|saved|created|added|set|scheduled)\b"
    r"|(?:\bis|\bare|['’]s|\bnow|\balready|\bstill) on\b"
    r"|نشط|مفعل|فعال|مؤكد|شغال|يعمل|محفوظ|مضبوط|فعلت|ضبطت|انشات|اضفت"
    r"|\bتم (?:تفعيل|ضبط|انشاء|تاكيد|تعيين|اعداد|حفظ|اضافه)")
_ALERT_PROMISE = re.compile(
    r"\b(?:i['’]ll|i will|i['’]m going to|you['’]ll (?:be|get)|you will (?:be|get)) (?:\w+ ){0,2}?"
    r"(?:notif|alert|warn|ping|message|let you know|tell you (?:when|once|as soon|if))"
    r"|\b(?:س|سوف |راح |رح )ا(?:نبه|بلغ|خبر|علم|رسل|شعر)|\bس(?:يصل|تصل|تتلق|يتم (?:تنبيه|اشعار))")
_ALERT_ASK = re.compile(r"\b(?:tell|notify|warn|let) me\b|نبهني|خبرني|بلغني|علمني")  # asked for without the word "alert"
_YES = re.compile(r"^(?:yes|yep|confirmed|it['’]s|it is|نعم|ايوه|اكيد|مؤكد)\b")
_DONE = re.compile(r"^\W*(?:done|all set|تم)\W*$")
_NO_CLAIM = re.compile(  # denied, cancelled, or only offered
    r"\bnot\b|n['’]t\b|\bno (?:\S+ ){0,3}(?:alerts?|notifications?)\b|\b(?:none|never|nothing|unable|fail\w*)\b"
    r"|(?<!be )\b(?:cancell?ed|removed|deleted)\b|\bif you(?:['’]d| would)? (?:like|want|wish|tell|give|prefer)\b"
    r"|\b(?:i can|i could|want|would|shall|let me|tell me|what|which)\b"
    r"|\bلا (?:يوجد|توجد|يعمل|استطيع|يمكن|اقدر|املك|اجد)|\b(?:لم|لن|غير|هل|بدون|حدد|ما في) |ليس|تعذر|فشل|الغاء|الغيت|\bحذف"
    r"|تريد|ترغب|اذا (?:اردت|رغبت|احببت)|اخبرني|يمكنني|\bاستطيع")
_PERCENT = re.compile(r"(\d{1,3})\s*(?:%|٪|percent|بالم)", re.IGNORECASE)
# These also promise a notice: after one of them only a sentence that names a battery alert is checked.
_OTHER_NOTICES = {"set_reminder", "list_reminders", "schedule_task", "list_scheduled_tasks", "lockdown_mode",
                  "create_rule", "start_watch", "list_rules"}


def check_battery_alert_claim(reply: str, user_message: str, earlier: str, tools_used: Iterable[str]) -> Tuple[str, str]:
    """(reply, "") when it is honest; else the reply without its false "alert is active" sentences, and the correction.

    ``earlier`` is the text just before this turn, so that "are you sure?" about a battery alert is covered too.
    """
    def about_alerts(text: str) -> bool:
        return bool(_BATTERY.search(text) and (_ALERT.search(text) or _ALERT_ASK.search(text)))

    asked = about_alerts(_norm(user_message)) and "cancel_battery_alert" not in tools_used
    on_topic = asked or about_alerts(_norm(f"{earlier} {user_message}"))
    other = bool(_OTHER_NOTICES.intersection(tools_used))
    parts = re.split(r"((?<=[.!?؟])\s+|\n+)", reply)  # sentence, separator, sentence, ...
    claims = []
    for i, sentence in enumerate(parts[::2]):
        text = _norm(sentence)
        if not text or re.search(r"[?؟]\W*$", sentence) or _NO_CLAIM.search(text):
            continue
        battery, alert, on = (bool(rx.search(text)) for rx in (_BATTERY, _ALERT, _ALERT_ON))
        if other:
            claimed = battery and alert and on
        else:
            claimed = (asked and _DONE.match(text)) or (battery or on_topic) and (
                (alert and on) or _ALERT_PROMISE.search(text) or (_YES.match(text) and (on or len(text) < 20)))
        if claimed:
            claims.append((2 * i, sentence))
    if not claims:
        return reply, ""
    arabic = bool(re.search("[\u0600-\u06ff]", user_message or reply))
    try:
        saved = get_battery_monitor().list()
    except (sqlite3.Error, OSError) as err:
        logger.warning("Saved battery alerts could not be read: %s", err)
        saved, note = [], ("تعذرت قراءة تنبيهات البطارية المحفوظة، فلا يمكنني تأكيد أن أي تنبيه مفعّل." if arabic else
                           "I can't read the saved battery alerts right now, so I can't confirm that one is active.")
    else:
        if saved:
            levels = ("، " if arabic else ", ").join(
                (f"عند {a['threshold_percent']}% أو {'أقل' if a['direction'] == 'lte' else 'أكثر'}" if arabic else
                 f"at or {'below' if a['direction'] == 'lte' else 'above'} {a['threshold_percent']}%") for a in saved)
            note = (f"تنبيهات البطارية المحفوظة الآن: {levels}. لا يوجد غيرها." if arabic else
                    f"Battery alerts saved right now: {levels}. There is no other one.")
        else:
            note = ("لا يوجد أي تنبيه بطارية محفوظ، فلا شيء قيد المراقبة الآن. أخبرني بالنسبة المطلوبة لأنشئه." if arabic else
                    "No battery alert is saved, so nothing is being watched. Tell me the percentage and I'll create it.")
    levels_saved = {a["threshold_percent"] for a in saved}
    wrong = set()
    for i, sentence in claims:
        named = {int(n) for n in _PERCENT.findall(sentence) or _PERCENT.findall(user_message or "")}
        if not saved or (named and not named & levels_saved):
            wrong.update((i, i + 1))  # the sentence and the separator after it
    if not wrong:
        return reply, ""
    logger.warning("Reply claimed a battery alert that is not saved; corrected.")
    return "".join(p for i, p in enumerate(parts) if i not in wrong).strip(), note
