"""Telegram integration service for AI Desktop Assistant.

Provides two-way remote control over Telegram long-polling and delivery functions.
"""
import os
import re
import json
import threading
import time
import urllib.request
from pathlib import Path
from typing import Callable, Optional

from src.config.paths import runtime_file
from src.config.log import get_logger, redact_secrets  # redact_secrets re-exported (audit S6)
from src.config.settings import get_config_value
from src.services.signals import CallbackSignal

import io
import urllib.error

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# Mobile hotspots silently drop ~half of NEW TCP connects to api.telegram.org, but a connection that is
# up answers in ~0.1 s. So: one pooled keep-alive Session, a short connect timeout and many connect
# retries (a failed connect sent nothing, so retrying can never duplicate a message).
CONNECT_TIMEOUT = 2.0
CONNECT_RETRIES = 6


class _PooledAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        # shortcut: binding 0.0.0.0 makes urllib3 skip IPv6 addresses (IPv4 only); revisit for IPv6-only networks
        kwargs["source_address"] = ("0.0.0.0", 0)
        super().init_poolmanager(*args, **kwargs)


_SESSION: Optional[requests.Session] = None
_SESSION_LOCK = threading.Lock()


def _session() -> requests.Session:
    global _SESSION
    with _SESSION_LOCK:
        if _SESSION is None:
            _SESSION = requests.Session()
            _SESSION.mount("https://", _PooledAdapter(
                pool_maxsize=4,
                max_retries=Retry(connect=CONNECT_RETRIES, read=0, status=0, other=0, backoff_factor=0)))
        return _SESSION


class _Body:
    def __init__(self, content: bytes):
        self._content = content

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self) -> bytes:
        return self._content


def _session_open(req, timeout: float) -> _Body:
    """Pooled request with urllib-style errors (TimeoutError / URLError / HTTPError) for the callers below."""
    try:
        r = _session().request(req.get_method(), req.full_url, data=req.data, headers=dict(req.header_items()),
                               timeout=(CONNECT_TIMEOUT, timeout))
    except requests.Timeout:
        raise TimeoutError("timed out") from None
    except requests.RequestException as e:  # class name only: the message embeds the token-bearing URL
        raise urllib.error.URLError(type(e).__name__) from None
    if r.status_code >= 400:
        raise urllib.error.HTTPError(req.full_url, r.status_code, r.reason, {}, io.BytesIO(r.content))
    return _Body(r.content)


_STD_URLOPEN = urllib.request.urlopen


def _urlopen(req, timeout: float):
    """Pooled transport. Defers to a patched urllib.request.urlopen (the tests' network guard)."""
    if urllib.request.urlopen is not _STD_URLOPEN:
        return urllib.request.urlopen(req, timeout=timeout)
    return _session_open(req, timeout)


SEND_TIMEOUT = 10.0
SEND_RETRY_DELAYS = (0.5, 1.5)  # 2 retries on timeout / network error
ACTION_TIMEOUT = 3.0
_ACTION_LOCK = threading.Lock()
POLL_TIMEOUT = 10  # Telegram long-poll seconds; socket timeout is this + 5

logger = get_logger(__name__)

def chunk_message(text: str, max_length: int = 4000) -> list[str]:
    """Split long text into safe chunks under Telegram's 4096-character limit."""
    if not text:
        return []
    if len(text) <= max_length:
        return [text]

    chunks = []
    remaining = text
    while remaining:
        if len(remaining) <= max_length:
            chunks.append(remaining)
            break

        # Find best split point near max_length (double newline, single newline, period, space)
        split_idx = remaining.rfind("\n\n", 0, max_length)
        if split_idx == -1 or split_idx < max_length // 2:
            split_idx = remaining.rfind("\n", 0, max_length)
        if split_idx == -1 or split_idx < max_length // 2:
            split_idx = remaining.rfind(". ", 0, max_length)
            if split_idx != -1:
                split_idx += 1  # include period
        if split_idx == -1 or split_idx < max_length // 2:
            split_idx = remaining.rfind(" ", 0, max_length)
        if split_idx == -1:
            split_idx = max_length

        chunk = remaining[:split_idx].strip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[split_idx:].strip()

    return chunks


def resolve_credentials(token: Optional[str] = None, chat_id: Optional[str] = None) -> tuple[str, str]:
    """Bot token and chat id: explicit arguments, else the canonical settings lookup."""
    return (
        str(token or get_config_value("TELEGRAM_BOT_TOKEN")).strip(),
        str(chat_id or get_config_value("TELEGRAM_CHAT_ID")).strip(),
    )


def _send_with_retry(req, timeout: float = SEND_TIMEOUT) -> dict:
    """POST with short retries on timeouts/network errors; HTTP errors (real API answers) are not retried."""
    for delay in (*SEND_RETRY_DELAYS, None):
        try:
            with _urlopen(req, timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError:
            raise
        except (TimeoutError, urllib.error.URLError):
            if delay is None:
                raise
            time.sleep(delay)
    raise AssertionError("unreachable")


def send_telegram_message(text: str, token: Optional[str] = None, chat_id: Optional[str] = None) -> bool:
    """Send text message to Telegram chat via Bot API, automatically splitting long messages into safe chunks."""
    bot_token, target_chat_id = resolve_credentials(token, chat_id)

    if not bot_token or not target_chat_id or not text or not str(text).strip():
        return False

    # Redact before splitting: a key cut in two by a chunk border would no longer match.
    chunks = chunk_message(redact_secrets(str(text).strip(), bot_token), max_length=4000)
    all_ok = True

    for chunk in chunks:
        url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        payload = {
            "chat_id": str(target_chat_id),
            "text": chunk
        }
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"}
        )
        try:
            res_json = _send_with_retry(req)
            if not res_json.get("ok"):
                all_ok = False
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            logger.warning("sendMessage HTTPError %s: %s", e.code, redact_secrets(err_body, bot_token))
            all_ok = False
        except Exception as e:
            logger.warning("sendMessage failed: %s", redact_secrets(e, bot_token))
            all_ok = False

    return all_ok


def send_telegram_message_async(text: str, token: Optional[str] = None, chat_id: Optional[str] = None) -> Optional[threading.Thread]:
    """Send text message to Telegram chat in a background daemon thread without blocking UI."""
    if not text or not str(text).strip():
        return None

    thread = threading.Thread(
        target=send_telegram_message,
        args=(text,),
        kwargs={"token": token, "chat_id": chat_id},
        daemon=True
    )
    thread.start()
    return thread


_EPH_LOCK = threading.Lock()


def _eph_file() -> Path:
    return runtime_file("telegram_ephemeral.json")


def _eph_load() -> list:
    try:
        data = json.loads(_eph_file().read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _eph_save(records: list) -> None:
    path = _eph_file()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(records), encoding="utf-8")
    os.replace(tmp, path)


def _eph_add(chat_id: str, message_id: int, delete_at: float) -> None:
    """Persist ids and deadline only, never the secret text."""
    with _EPH_LOCK:
        _eph_save(_eph_load() + [{"chat_id": str(chat_id), "message_id": message_id, "delete_at": delete_at}])


def _delete_ephemeral(api, chat_id: str, message_id: int) -> bool:
    """deleteMessage, then drop the record. A failed delete keeps it so the next sweep retries."""
    res = api.call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
    # Telegram says "message to delete not found" once it is gone; nothing left to retry.
    gone = "not found" in str(res.get("description", "")).lower()
    if not (res.get("ok") or gone):
        return False
    with _EPH_LOCK:
        _eph_save([r for r in _eph_load()
                   if not (r.get("chat_id") == str(chat_id) and r.get("message_id") == message_id)])
    return True


def _schedule_delete(api, chat_id: str, message_id: int, delay: float) -> None:
    timer = threading.Timer(delay, _delete_ephemeral, args=(api, chat_id, message_id))
    timer.daemon = True
    timer.start()


def send_ephemeral_secret(text: str, ttl_seconds: int = 60) -> bool:
    """Send a secret to the configured chat and delete it after ttl_seconds. Never logs or stores text.

    The one deliberate exception to redact_secrets: only for a Wi-Fi password the owner just asked to see.
    A Timer does the delete; the message id + deadline are also persisted so a restart can finish the job
    (see sweep_ephemeral_messages).
    """
    bot_token, chat_id = resolve_credentials()
    if not bot_token or not chat_id or not text:
        return False
    api = TelegramBotApi(bot_token)
    res = api.call("sendMessage", {"chat_id": chat_id, "text": text})
    message_id = (res.get("result") or {}).get("message_id") if res.get("ok") else None
    if message_id is None:
        logger.debug("ephemeral secret send failed")
        return False
    try:
        _eph_add(chat_id, message_id, time.time() + ttl_seconds)
    except OSError:
        logger.warning("could not persist ephemeral message record; relying on in-process timer")
    _schedule_delete(api, chat_id, message_id, ttl_seconds)
    logger.debug("ephemeral secret sent, message_id=%s", message_id)
    return True


def sweep_ephemeral_messages(api=None, reschedule: bool = True) -> int:
    """Delete overdue ephemeral messages now; re-arm timers for unexpired ones (startup) or leave them (shutdown).

    Returns the number of records handled. Call at startup (reschedule=True) and shutdown (False).
    """
    with _EPH_LOCK:
        records = _eph_load()
    if not records:
        return 0
    if api is None:
        bot_token, _ = resolve_credentials()
        if not bot_token:
            return 0
        api = TelegramBotApi(bot_token)
    now = time.time()
    for r in records:
        try:
            chat_id, message_id, delete_at = str(r["chat_id"]), r["message_id"], float(r["delete_at"])
        except (KeyError, TypeError, ValueError):
            continue
        if delete_at <= now:
            _delete_ephemeral(api, chat_id, message_id)
        elif reschedule:
            _schedule_delete(api, chat_id, message_id, delete_at - now)
    return len(records)


# Bot API upload limits (sendDocument 50 MB, sendPhoto 10 MB).
MAX_DOCUMENT_BYTES = 50 * 1024 * 1024
MAX_PHOTO_BYTES = 10 * 1024 * 1024
_CAPTION_LIMIT = 1024
UPLOAD_TIMEOUT = (10, 30)  # (connect, read/write) seconds; uploads need far more than the 2 s API connect
UPLOAD_ATTEMPTS = 2  # one automatic retry on timeout / connection error


def _safe_caption(caption: str, bot_token: str) -> str:
    """Redact before cutting: a key cut in two by the limit would no longer match."""
    text = redact_secrets(caption, bot_token)
    return text if len(text) <= _CAPTION_LIMIT else text[:_CAPTION_LIMIT - 3] + "..."


def _safe_name(path: Path, bot_token: str) -> str:
    """File name shown in the chat: secrets removed, extension kept."""
    name = redact_secrets(path.stem, bot_token) + redact_secrets(path.suffix, bot_token)
    return re.sub("[<>]", "", redact_secrets(name, bot_token))


def _post_file(
    method: str,
    field: str,
    file_path: str,
    caption: str,
    token: Optional[str],
    chat_id: Optional[str],
    max_bytes: int,
    content_type: Optional[str] = None,
) -> bool:
    """Upload a local file with a streamed multipart POST (never reads it into memory)."""
    bot_token, target_chat_id = resolve_credentials(token, chat_id)

    path = Path(file_path).expanduser().resolve()
    if not path.is_file() or not bot_token or not target_chat_id:
        return False
    try:
        size = path.stat().st_size
    except OSError:
        return False
    if size > max_bytes:
        logger.warning("%s: file too large (%d > %d bytes), not sent", method, size, max_bytes)
        return False

    data = {"chat_id": str(target_chat_id)}
    if caption:
        data["caption"] = _safe_caption(caption, bot_token)

    for attempt in range(UPLOAD_ATTEMPTS):
        try:
            with open(path, "rb") as fh:
                name = _safe_name(path, bot_token)
                file_tuple = (name, fh, content_type) if content_type else (name, fh)
                resp = _session().post(
                    f"https://api.telegram.org/bot{bot_token}/{method}",
                    data=data,
                    files={field: file_tuple},
                    timeout=UPLOAD_TIMEOUT,
                )
            return bool(resp.json().get("ok"))
        except (TimeoutError, requests.Timeout, requests.ConnectionError) as err:
            # shortcut: a retry after a write timeout can rarely duplicate the upload; accepted over losing it
            logger.warning("%s failed (attempt %d/%d): %s", method, attempt + 1, UPLOAD_ATTEMPTS,
                           redact_secrets(err, bot_token))
        except Exception as err:
            logger.warning("%s failed: %s", method, redact_secrets(err, bot_token))
            return False
    return False


def send_telegram_document(
    file_path: str,
    caption: str = "",
    token: Optional[str] = None,
    chat_id: Optional[str] = None
) -> bool:
    """Send a local file (e.g. PDF) to the Telegram chat (max 50 MB)."""
    return _post_file("sendDocument", "document", file_path, caption, token, chat_id, MAX_DOCUMENT_BYTES)


def resolve_send_path(file_path: str) -> Path:
    """Expand a user path; a relative path missing from the cwd falls back to the Desktop."""
    path = Path(str(file_path).strip().strip('"')).expanduser()
    if path.is_absolute() or path.exists():
        return path
    return Path.home() / "Desktop" / path


def send_file(
    file_path: str,
    caption: Optional[str] = None,
    token: Optional[str] = None,
    chat_id: Optional[str] = None,
) -> tuple[bool, str]:
    """Send any local file to the configured chat via sendDocument.

    Returns (ok, message); message is the sent filename on success, else a clear error.
    """
    if not str(file_path or "").strip():
        return False, "No file path given."
    bot_token, target_chat_id = resolve_credentials(token, chat_id)
    if not bot_token or not target_chat_id:
        return False, "Telegram is not configured: set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env."
    path = resolve_send_path(file_path)
    if not path.is_file():
        return False, f"File not found: {path}"
    try:
        size = path.stat().st_size
    except OSError as err:
        return False, f"Cannot read file '{path}': {err}"
    if size > MAX_DOCUMENT_BYTES:
        return False, (
            f"File '{path.name}' is {size / (1024 * 1024):.1f} MB, over Telegram's "
            f"{MAX_DOCUMENT_BYTES // (1024 * 1024)} MB bot upload limit."
        )
    if not _post_file("sendDocument", "document", str(path), caption or "",
                      bot_token, target_chat_id, MAX_DOCUMENT_BYTES):
        return False, f"Telegram rejected or failed to receive '{path.name}'."
    return True, path.name


def send_telegram_photo(
    image_path: str,
    caption: str = "",
    token: Optional[str] = None,
    chat_id: Optional[str] = None
) -> bool:
    """Send an image to the Telegram chat via sendPhoto (max 10 MB)."""
    ext = Path(image_path).suffix.lower()
    content_type = "image/png" if ext == ".png" else "image/jpeg" if ext in (".jpg", ".jpeg") else None
    tmp = None
    try:  # multi-MB PNGs time out on slow links: upload a JPEG (q85, <=1920 px) instead
        from PIL import Image
        with Image.open(image_path) as img:
            img = img.convert("RGB")
            if img.width > 1920:
                img = img.resize((1920, max(1, round(img.height * 1920 / img.width))), Image.LANCZOS)
            tmp = runtime_file(f"tg_upload_{os.getpid()}_{threading.get_ident()}.jpg")
            img.save(tmp, format="JPEG", quality=85, optimize=True)
        image_path, content_type = str(tmp), "image/jpeg"
    except Exception as err:
        logger.debug("photo compression skipped: %s", err)
    try:
        return _post_file("sendPhoto", "photo", image_path, caption, token, chat_id, MAX_PHOTO_BYTES, content_type)
    finally:
        if tmp is not None:
            Path(tmp).unlink(missing_ok=True)


def send_photo(
    image_bytes: bytes,
    caption: str = "",
    token: Optional[str] = None,
    chat_id: Optional[str] = None
) -> bool:
    """Send in-memory JPEG bytes via sendPhoto (nothing touches disk)."""
    bot_token, target_chat_id = resolve_credentials(token, chat_id)
    if not image_bytes or not bot_token or not target_chat_id or len(image_bytes) > MAX_PHOTO_BYTES:
        return False
    data = {"chat_id": str(target_chat_id)}
    if caption:
        data["caption"] = _safe_caption(caption, bot_token)
    try:
        resp = _session().post(
            f"https://api.telegram.org/bot{bot_token}/sendPhoto",
            data=data,
            files={"photo": ("camera.jpg", image_bytes, "image/jpeg")},
            timeout=UPLOAD_TIMEOUT,
        )
        return bool(resp.json().get("ok"))
    except Exception as err:
        logger.warning("sendPhoto failed: %s", redact_secrets(err, bot_token))
        return False


def send_telegram_photo_async(
    image_path: str,
    caption: str = "",
    token: Optional[str] = None,
    chat_id: Optional[str] = None
) -> Optional[threading.Thread]:
    """Send photo to Telegram chat in a background daemon thread without blocking UI."""
    if not image_path:
        return None

    thread = threading.Thread(
        target=send_telegram_photo,
        args=(image_path,),
        kwargs={"caption": caption, "token": token, "chat_id": chat_id},
        daemon=True
    )
    thread.start()
    return thread


class TelegramBotApi:
    """Minimal JSON Bot API caller. Injectable so tests never touch the network.

    The token is part of the URL, so URLs are never logged.
    """

    def __init__(self, bot_token: str, timeout: float = 15.0):
        self._token = bot_token
        self._timeout = timeout

    def call(self, method: str, payload: dict) -> dict:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{self._token}/{method}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            if method == "sendMessage":
                return _send_with_retry(req, min(self._timeout, SEND_TIMEOUT))
            if method == "sendChatAction":  # cosmetic: short timeout, skipped while another one is in flight
                if not _ACTION_LOCK.acquire(blocking=False):
                    return {"ok": False}
                try:
                    with _urlopen(req, ACTION_TIMEOUT) as resp:
                        return json.loads(resp.read().decode("utf-8"))
                finally:
                    _ACTION_LOCK.release()
            with _urlopen(req, self._timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as err:
            logger.warning("Bot API %s failed: %s", method, type(err).__name__)
            return {"ok": False}


class TypingIndicator:
    """Keeps Telegram's "typing…" status alive (it expires after ~5s) until stop(); capped so it can't leak."""

    def __init__(self, api, chat_id: str, interval: float = 4.0, max_seconds: float = 180.0):
        self._api, self._chat_id = api, chat_id
        self._interval, self._max = interval, max_seconds
        self._stop = threading.Event()

    def start(self) -> "TypingIndicator":
        threading.Thread(target=self._loop, name="UltronTelegramTyping", daemon=True).start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        deadline = time.monotonic() + self._max
        while not self._stop.is_set() and time.monotonic() < deadline:
            self._api.call("sendChatAction", {"chat_id": self._chat_id, "action": "typing"})
            self._stop.wait(self._interval)


CANCEL_WORDS = ("cancel", "إلغاء", "الغاء")


_STATUS_LABELS = {
    "approved": "تمت الموافقة",
    "denied": "تم الرفض",
    "expired": "انتهت المهلة (تم الرفض)",
}


def _background(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, name="UltronTelegramApproval", daemon=True).start()


LATE_PIN_WINDOW_S = 600  # how long after a PIN prompt a stray PIN reply is still swallowed


_ENV_UNREADABLE_AR = "تعذر قراءة ملف الإعدادات (.env)، لذلك لا يمكن قبول أي موافقة الآن. أغلق أي برنامج يستخدمه ثم أعد المحاولة."


class TelegramApprovalBridge:
    """Delivers approval requests as inline keyboards and handles the callbacks.

    A callback is honoured only if the chat id AND the sender user id are the
    owner's, and the nonce + args-hash prefix match a live, unused request.
    Bot API replies are sent via ``dispatch`` (a background thread by default)
    so the polling listener never waits on them.
    """

    def __init__(self, manager, api, chat_id: str, owner_user_id: Optional[str] = None,
                 dispatch: Callable[[Callable[[], None]], None] = _background):
        self._manager = manager
        self._api = api
        self._chat_id = str(chat_id)
        # In a private chat with the bot, chat.id == the owner's user id.
        self._owner_user_id = str(owner_user_id or chat_id)
        self._dispatch = dispatch
        self._lock = threading.Lock()
        self._messages: dict = {}  # request id -> (message_id, text)
        self._pin_pending: list = []  # request ids awaiting a PIN reply, oldest first
        self._last_pin_prompt = float("-inf")  # monotonic time of the last PIN prompt (A-6 late-reply window)

    @staticmethod
    def request_text(req) -> str:
        # Plain-language summary only: raw args / code stay in the HUD's technical details.
        from src.agent.approvals import CARD_LIMIT, TELEGRAM_CARD, describe_action_ar  # lazy: agent imports this module
        action = redact_secrets(describe_action_ar(req.tool_name, req.args, req.summary))[
            :CARD_LIMIT if req.tool_name == "create_rule" else TELEGRAM_CARD]
        secs = int(req.expires_at - req.created_at)
        return f"مطلوب موافقتك\nالإجراء: {action}\nصالح لمدة {secs} ثانية."

    def send_request(self, req) -> None:
        text, markup = self.request_text(req), None
        h = req.args_hash[:16]
        from src.agent.approvals import describe_recipe, hud_only  # lazy: agent imports this module
        if hud_only(req.tool_name, req.args):  # only a notice: this card cannot be shown here in full
            text = (f"مطلوب موافقتك في لوحة الموافقات على الجهاز، فالخطوات كاملة لا تظهر إلا هناك.\n"
                    f"الإجراء: {describe_recipe(req.args, arabic=True, steps=False)}")
            with self._lock:
                self._last_pin_prompt = time.monotonic()  # a PIN sent here out of habit must not reach the AI
        elif self._manager.pin_required:
            # PIN mode: no buttons. The owner's next message is the PIN (see handle_message).
            from src.agent.approvals import pin_prompt_ar  # lazy: agent imports this module
            text = pin_prompt_ar(req.tool_name, req.args, req.summary)
            with self._lock:
                self._pin_pending.append(req.id)
                self._last_pin_prompt = time.monotonic()
        else:
            markup = {"inline_keyboard": [[
                {"text": "موافقة", "callback_data": f"ap:a:{req.id}:{h}"},
                {"text": "رفض", "callback_data": f"ap:d:{req.id}:{h}"},
            ]]}
        if req.meta.get("repeat"):
            from src.agent.recovery import MAY_HAVE_WORKED  # lazy: agent imports this module
            text = f"انتبه: {MAY_HAVE_WORKED[1]}.\n{text}"  # first, where no length limit cuts it

        def _send():
            payload = {"chat_id": self._chat_id, "text": text}
            if markup:
                payload["reply_markup"] = markup
            res = self._api.call("sendMessage", payload)
            msg_id = ((res or {}).get("result") or {}).get("message_id")
            if msg_id is not None:
                with self._lock:
                    self._messages[req.id] = (msg_id, text)

        self._dispatch(_send)

    def on_resolved(self, req) -> None:
        """Edit the original message to its final status (also for HUD/expiry)."""
        with self._lock:
            entry = self._messages.pop(req.id, None)
            if req.id in self._pin_pending:
                self._pin_pending.remove(req.id)
        label = _STATUS_LABELS.get(req.status)
        if not entry or not label:
            return
        msg_id, text = entry
        self._dispatch(lambda: self._api.call("editMessageText", {
            "chat_id": self._chat_id, "message_id": msg_id, "text": f"{text}\n\n{label}",
        }))

    def _say(self, text: str) -> None:
        self._dispatch(lambda: self._api.call("sendMessage", {"chat_id": self._chat_id, "text": text}))

    def handle_message(self, message: dict) -> bool:
        """Consume the owner's message as a PIN/cancel reply while a PIN request is pending.

        Returns True when the message was taken (it must then not be logged or sent to the
        LLM). The PIN text is never logged or echoed, and the message is deleted from the chat.
        """
        message = message or {}
        chat_id = str((message.get("chat") or {}).get("id", ""))
        user_id = str((message.get("from") or {}).get("id", ""))
        if chat_id != self._chat_id or user_id != self._owner_user_id:
            return False
        with self._lock:
            pending = [r for r in self._pin_pending
                       if getattr(self._manager.get(r), "status", "") == "pending"]
            self._pin_pending[:] = pending
        text, msg_id = str(message.get("text", "")).strip(), message.get("message_id")
        if not pending and self._manager.pin_required and time.monotonic() - self._last_pin_prompt < LATE_PIN_WINDOW_S:
            # A-6: a PIN typed after its request expired/resolved must not reach logs, HUD or the LLM.
            from src.security import pin as pin_mod  # lazy: keeps module import light
            # N-22: swallow the real PIN (exact hash match), plus a no-space PIN-length message with a digit in it
            # (a mistyped numeric PIN). Word commands like "lock", "mute", "status" have no digit and pass through.
            near_pin = pin_mod.valid_pin_format(text) and " " not in text and any(c.isdigit() for c in text)
            if near_pin or pin_mod.verify_pin(text, self._manager._pin_hash()):
                if msg_id is not None:
                    self._dispatch(lambda: self._api.call("deleteMessage", {"chat_id": self._chat_id, "message_id": msg_id}))
                self._say("لا يوجد طلب موافقة قيد الانتظار.")
                return True
        if not pending or not self._manager.pin_required:
            return False
        from src.agent.control_intents import cancel_rule_id  # lazy: agent imports this module
        if cancel_rule_id(text):  # "cancel r1" during a shutdown countdown is not a wrong PIN for another request
            return False
        rid = pending[-1]
        if msg_id is not None:
            self._dispatch(lambda: self._api.call("deleteMessage", {"chat_id": self._chat_id, "message_id": msg_id}))

        if text.lower() in CANCEL_WORDS:
            self._manager.cancel(rid, "telegram")
            self._say("تم إلغاء الطلب.")
            return True
        try:
            res = self._manager.verify_pin_and_approve(rid, text, "telegram")
        except Exception as err:  # fail closed: deny, and the PIN text never reaches commands/logs/LLM
            logger.error("PIN verification failed: %s", type(err).__name__)
            try:
                self._manager.cancel(rid, "telegram")
            except Exception as cancel_err:
                logger.error("Cancelling the request failed: %s", type(cancel_err).__name__)
            self._say("تعذر التحقق من الرمز السري، تم إلغاء الطلب.")
            return True
        if res.outcome == "approved":
            self._say("تم قبول الرمز السري — جارٍ التنفيذ...")
        elif res.outcome == "wrong_pin":
            self._say(f"الرمز السري غير صحيح. المحاولات المتبقية: {res.attempts_left}.")
        elif res.outcome == "locked":
            self._say("تجاوزت عدد المحاولات المسموح بها. تم رفض الطلب.")
        elif res.outcome == "pin_locked":
            self._say("تم قفل التحقق من الرمز السري مؤقتاً بسبب محاولات خاطئة كثيرة. حاول لاحقاً.")
        elif res.outcome == "config_unreadable":
            self._say(_ENV_UNREADABLE_AR)
        else:
            self._say("هذا الطلب لم يعد قيد الانتظار.")
        return True

    def _answer(self, cq_id, text: str) -> None:
        if cq_id is not None:
            self._dispatch(lambda: self._api.call("answerCallbackQuery", {"callback_query_id": cq_id, "text": text}))

    def handle_callback_query(self, cq: dict) -> str:
        """Process one callback_query update. Returns the outcome string."""
        cq = cq or {}
        cq_id = cq.get("id")
        chat_id = str(((cq.get("message") or {}).get("chat") or {}).get("id", ""))
        user_id = str((cq.get("from") or {}).get("id", ""))
        if chat_id != self._chat_id or user_id != self._owner_user_id:
            logger.warning("Rejected approval callback from unauthorized chat/user")
            self._answer(cq_id, "غير مصرح لك.")
            return "forbidden"

        parts = str(cq.get("data", "")).split(":")
        if len(parts) != 4 or parts[0] != "ap" or parts[1] not in ("a", "d"):
            self._answer(cq_id, "إجراء غير معروف.")
            return "unknown"
        _, action, request_id, hash_prefix = parts

        result = self._manager.resolve(request_id, approve=(action == "a"), via="telegram",
                                       expected_hash=hash_prefix)
        replies = {
            "approved": "تمت الموافقة — جارٍ التنفيذ.",
            "denied": "تم الرفض.",
            "expired": "انتهت مهلة هذا الطلب.",
            "already_used": "تمت معالجة هذا الطلب مسبقاً.",
            "hash_mismatch": "الطلب غير مطابق، تم الرفض.",
            "forbidden_channel": "لا يمكن الموافقة على هذا الطلب من تيليجرام.",
            "pin_required": "مطلوب الرمز السري: أرسله كرد على رسالة الطلب.",
            "unknown": "طلب غير معروف أو منتهي.",
            "config_unreadable": _ENV_UNREADABLE_AR,
        }
        self._answer(cq_id, replies.get(result.outcome, "لم تتم المعالجة."))
        if result.outcome == "expired" and result.request is not None:
            self.on_resolved(result.request)  # make sure the message shows Expired
        return result.outcome


_OFFSET_FILE = "telegram_offset.json"


BACKOFF_STEPS = (1.0, 2.0, 5.0, 15.0)  # consecutive polling failures -> sleep seconds (capped)


def _bot_id(token: Optional[str]) -> str:
    return (token or "").split(":", 1)[0]


def load_update_offset(token: Optional[str]) -> int:
    """Last persisted getUpdates offset for this bot (0 if none/corrupt/other bot)."""
    try:
        data = json.loads(runtime_file(_OFFSET_FILE).read_text(encoding="utf-8"))
        if data.get("bot_id") == _bot_id(token):
            return max(0, int(data.get("offset", 0)))
    except FileNotFoundError:
        pass
    except Exception as err:
        logger.warning("Ignoring unreadable Telegram offset file: %s", type(err).__name__)
    return 0


def save_update_offset(token: Optional[str], offset: int) -> None:
    """Atomically persist the getUpdates offset so a restart does not replay old messages."""
    target = runtime_file(_OFFSET_FILE)
    tmp = target.with_name(target.name + ".tmp")
    try:
        tmp.write_text(json.dumps({"bot_id": _bot_id(token), "offset": int(offset)}), encoding="utf-8")
        os.replace(tmp, target)
    except Exception as err:
        logger.warning("Could not persist Telegram update offset: %s", type(err).__name__)


class TelegramRemoteListener:
    """Long-polls Telegram getUpdates for phone remote control (Qt-free).

    The headless runtime (main.py) calls ``run()`` on a plain ``threading.Thread``;
    ``remote_command_received`` is a ``CallbackSignal`` invoked on that thread.
    """

    remote_command_received = CallbackSignal()

    def __init__(self, bot_token: Optional[str] = None, allowed_chat_id: Optional[str] = None,
                 callback_handler: Optional[Callable[[dict], object]] = None,
                 message_interceptor: Optional[Callable[[dict], bool]] = None,
                 owner_user_id: Optional[str] = None):
        self._token, self._allowed_chat_id = resolve_credentials(bot_token, allowed_chat_id)
        # Explicit owner only; in a private chat chat.id == the owner's user id (see run()).
        self._owner_user_id = str(owner_user_id or "").strip()
        self._is_running = True
        self._failures = 0
        self._offset = load_update_offset(self._token)
        # Handles inline-keyboard callback_query updates (approval buttons). It must
        # return quickly; the approval bridge does its network I/O off this thread.
        self._callback_handler = callback_handler
        # Gets each authorized message first; True means "consumed" (e.g. a PIN reply), so it
        # is neither logged nor emitted as a command.
        self._message_interceptor = message_interceptor

    def stop(self) -> None:
        """Cleanly stop long polling."""
        self._is_running = False

    def run(self) -> None:
        """Poll getUpdates and emit remote_command_received for authorized messages."""
        if not self._token or not self._allowed_chat_id:
            logger.error("Missing bot token or allowed chat ID; Telegram polling aborted")
            return
        if owner_config_error(self._allowed_chat_id, self._owner_user_id):
            logger.error(owner_config_error(self._allowed_chat_id, self._owner_user_id))
            return
        owner_id = self._owner_user_id or self._allowed_chat_id

        logger.info("Started polling Telegram getUpdates for chat_id %s", self._allowed_chat_id)
        global _ACTIVE
        _ACTIVE = self

        while self._is_running:
            try:
                poll_url = (
                    f"https://api.telegram.org/bot{self._token}/getUpdates"
                    f"?offset={self._offset}&timeout={POLL_TIMEOUT}"
                )
                req = urllib.request.Request(poll_url)
                with _urlopen(req, POLL_TIMEOUT + 5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))

                if not data.get("ok"):
                    raise RuntimeError(f"Telegram getUpdates not ok (error_code={data.get('error_code')})")

                for update in data.get("result", []):
                    if not self._is_running:
                        break

                    update_id = update.get("update_id", 0)
                    if update_id < self._offset:  # already processed (redelivery): never run twice
                        continue
                    self._offset = update_id + 1
                    # Persist before handling: at-most-once, so a restart never replays commands.
                    save_update_offset(self._token, self._offset)

                    callback_query = update.get("callback_query")
                    if callback_query is not None:
                        if self._callback_handler is not None:
                            try:
                                self._callback_handler(callback_query)
                            except Exception as cb_err:
                                logger.error("Callback handling error: %s", redact_secrets(cb_err, self._token))
                        continue

                    message = update.get("message")  # channel_post has no sender: never a command
                    if not message:
                        continue

                    chat_id_str = str((message.get("chat") or {}).get("id", ""))
                    user_id_str = str((message.get("from") or {}).get("id", ""))

                    # Both the owner's chat AND the owner's user id (group members are not the owner).
                    if chat_id_str != self._allowed_chat_id or user_id_str != owner_id:
                        logger.warning("Ignored message from unauthorized chat_id %s / user_id %s",
                                       chat_id_str, user_id_str)
                        continue

                    if self._message_interceptor is not None:
                        try:
                            if self._message_interceptor(message):
                                continue
                        except Exception as ic_err:
                            # Fail closed: the text may be a PIN, so it is never logged or run.
                            logger.error("Message interceptor error: %s", type(ic_err).__name__)
                            send_telegram_message_async("تعذرت معالجة الرسالة، يرجى إعادة إرسالها.",
                                                        token=self._token, chat_id=self._allowed_chat_id)
                            continue

                    text = message.get("text", "").strip()
                    if text:
                        logger.info("Incoming remote command from Telegram: %s", text)
                        self.remote_command_received.emit(text)

                if self._failures:
                    logger.info("Telegram connection restored after %d failed polls", self._failures)
                    self._failures = 0

            except Exception as e:
                # Exponential backoff; warn once when the connection drops, DEBUG on retries.
                self._failures += 1
                if self._failures == 1:
                    logger.warning("Telegram connection lost: %s", redact_secrets(e, self._token))
                else:
                    logger.debug("Telegram poll retry %d: %s", self._failures, redact_secrets(e, self._token))
                time.sleep(BACKOFF_STEPS[min(self._failures, len(BACKOFF_STEPS)) - 1])
        if _ACTIVE is self:
            _ACTIVE = None


def owner_config_error(chat_id: str, owner_user_id: str) -> Optional[str]:
    """Why polling must not start, or None. A group/channel chat (negative id) needs an explicit owner."""
    if str(chat_id or "").strip().startswith("-") and not str(owner_user_id or "").strip():
        return ("TELEGRAM_CHAT_ID is a group/channel but TELEGRAM_OWNER_USER_ID is not set; "
                "Telegram polling disabled")
    return None


_ACTIVE: Optional["TelegramRemoteListener"] = None  # listener currently inside run() (HUD health)


def polling_state() -> str:
    """"polling" while getUpdates is healthy, else "offline" (stopped, or failing and backing off)."""
    lst = _ACTIVE
    return "polling" if lst is not None and lst._is_running and not lst._failures else "offline"

