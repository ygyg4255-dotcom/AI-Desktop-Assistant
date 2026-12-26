"""Zero-cost post-execution verifiers: check the real state after a tool reports success.

A verifier gets (tool_input, result) and returns a failure detail string, or None when the
check passes or cannot be made. ``verify_result`` never raises.
"""
import re
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

from src.agent.local_router import _norm
from src.agent.tools.apps import APP_URI_MAP, _process_name
from src.agent.tools.base import ToolResult
from src.agent.tools.files import resolve_user_path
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


def _app_open(inp: Dict[str, Any], res: ToolResult) -> Optional[str]:
    # shortcut: only apps launched from a PATH executable are checked (Store/URI apps have no
    # predictable process name); upgrade to a window-title check if those matter.
    name = str(inp.get("app_name") or "").strip()
    exe = shutil.which(name) if name and name.lower() not in APP_URI_MAP else None
    if not exe:
        return None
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
_OTHER_NOTICES = {"set_reminder", "list_reminders", "schedule_task", "list_scheduled_tasks", "lockdown_mode"}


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
