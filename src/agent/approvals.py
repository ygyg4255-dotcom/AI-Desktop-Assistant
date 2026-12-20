"""Out-of-band approval flow for dangerous tool calls (audit S5a).

A tool call that needs approval becomes an ``ApprovalRequest``:

- its id is an unguessable nonce (``secrets.token_urlsafe``);
- it is bound to a SHA-256 hash of the tool name + the exact (deep-copied) args;
- it expires after ``ttl`` seconds (default 120) and is DENIED on expiry;
- it is single-use: it leaves the ``pending`` state exactly once;
- only the channels in ``approver_channels`` may resolve it; ``voice`` never can.

Nothing blocks while a request is pending. When a request is approved the
registered ``runner`` executes the stored args (never caller-supplied args)
exactly once, on a ``dispatch`` worker (a daemon thread by default).

PIN mode: when ``APPROVAL_PIN_HASH`` is configured, approving requires the PIN via
``verify_pin_and_approve`` (a correct PIN executes immediately, 3 wrong ones deny the
request); plain ``resolve(approve=True)`` is refused. Denying never needs a PIN.
The raw PIN is never stored, logged or returned.
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import secrets
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.config.log import get_logger, redact_secrets
from src.security import pin as pin_mod

logger = get_logger(__name__)

# Origin channels
CHANNEL_LOCAL = "local"
CHANNEL_HUD = "hud"
CHANNEL_TELEGRAM = "telegram"
CHANNEL_VOICE = "voice"

# Who may approve a request, by origin. Voice is never an approver: a spoken
# "yes" could come from the TV, a recording, or the request itself.
APPROVERS_BY_ORIGIN: Dict[str, frozenset] = {
    CHANNEL_TELEGRAM: frozenset({CHANNEL_TELEGRAM, CHANNEL_HUD}),
    CHANNEL_HUD: frozenset({CHANNEL_HUD}),
    CHANNEL_VOICE: frozenset({CHANNEL_HUD, CHANNEL_TELEGRAM}),
    CHANNEL_LOCAL: frozenset({CHANNEL_HUD}),
}

DEFAULT_TTL = 120.0
MIN_HASH_PREFIX = 16  # hex chars a caller must echo back (Telegram callback_data is <= 64 bytes)

# Status values
PENDING = "pending"
APPROVED = "approved"
DENIED = "denied"
EXPIRED = "expired"

# Resolve outcomes (in addition to APPROVED / DENIED / EXPIRED)
UNKNOWN = "unknown"
ALREADY_USED = "already_used"
HASH_MISMATCH = "hash_mismatch"
FORBIDDEN_CHANNEL = "forbidden_channel"
PIN_REQUIRED = "pin_required"  # resolve(approve=True) while a PIN is configured
WRONG_PIN = "wrong_pin"
LOCKED = "locked"  # too many wrong PINs: request denied
PIN_LOCKED_OUT = "pin_locked"  # process-wide lockout active: nothing was verified
MAX_PIN_ATTEMPTS = 3
# Process-wide limit shared by /approve, Telegram and /config/pin: after PIN_FAIL_LIMIT wrong PINs in a
# row everyone is locked out, 30 s then doubling per further lockout up to 15 min. A correct PIN resets it.
PIN_FAIL_LIMIT = 5
PIN_LOCKOUT_BASE = 30.0
PIN_LOCKOUT_MAX = 900.0


# Session trust: after a PIN-verified approval of one of these, the same kind of interactive,
# medium-risk calls skip the card for ALTRON_SESSION_TRUST_SECONDS. Allow-list only: everything
# else (file_delete/move/write, code_edit, terminal_execute, gmail_send_email, power_control,
# app_close, window_close, browser_close_tab, ...) always asks.
TRUSTED_TOOLS = frozenset({"gui_hotkey", "gui_type", "app_open", "browser_open_url", "browser_switch_tab"})
DEFAULT_TRUST_SECONDS = 180


def _trust_seconds() -> float:
    from src.config.settings import get_config_value
    try:
        return max(0.0, float(get_config_value("ALTRON_SESSION_TRUST_SECONDS", default=str(DEFAULT_TRUST_SECONDS))))
    except ValueError:
        return float(DEFAULT_TRUST_SECONDS)


def args_hash(tool_name: str, args: Dict[str, Any]) -> str:
    """Canonical SHA-256 of tool name + args (key order does not matter)."""
    canonical = json.dumps(
        {"tool": tool_name, "args": args},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=repr,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def summarize_args(args: Dict[str, Any], limit: int = 300) -> str:
    """Short, single-string preview of the args for display (truncated)."""
    try:
        text = json.dumps(args, ensure_ascii=False, sort_keys=True, default=repr)
    except Exception:
        text = repr(args)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _clean(value: Any, limit: int = 0) -> str:
    """One display line: bidi/zero-width (Unicode Cf) characters removed, whitespace collapsed (card spoofing)."""
    text = "".join(c for c in str(value if value is not None else "") if unicodedata.category(c) != "Cf")
    text = " ".join(text.split())
    return text[:limit] if limit else text


def _where(path: Any) -> tuple:
    """(file name, friendly parent folder) for a user path."""
    p = _clean(path).strip('"').replace("\\", "/").rstrip("/")
    name = p.rsplit("/", 1)[-1] or p or "?"
    parent = p.rsplit("/", 1)[0].rsplit("/", 1)[-1] if "/" in p else ""
    return name, ("" if parent in ("", "~", ".") else parent)


def _command_card(tool_name: str, a: Dict[str, Any], head: str, said_label: str) -> str:
    """L-4: the real command (<=300 chars) leads; the model's own summary is labelled and comes after."""
    text = redact_secrets(_clean(a.get("command") or a.get("prompt") or ""))
    said = _clean(a.get("summary"))
    if len(text) > 300:  # N-11: what triggered the ask may sit at the end, so show head and tail
        text = f"{text[:190]} … (+{len(text) - 280} more chars) … {text[-90:]}"
    out = f"{head}: {text}" if text else head
    return f"{out}\n{said_label}: {said[:150]}" if said else out


def describe_action(tool_name: str, args: Dict[str, Any], fallback: str = "") -> str:
    """Plain-language one-line description of a gated call (no raw args or code)."""
    a = args or {}
    name, parent = _where(a.get("path") or a.get("source"))
    loc = f" from {parent}" if parent else ""
    dest_name, dest_parent = _where(a.get("destination"))
    if tool_name == "file_delete":
        return f"Move `{name}`{loc} to Recycle Bin"
    if tool_name == "file_write":
        return f"Write to `{name}`{loc}"
    if tool_name == "file_move":
        return f"Move `{name}`{loc} to {dest_parent or dest_name}"
    if tool_name == "file_copy":
        return f"Copy `{name}`{loc} to {dest_parent or dest_name}"
    if tool_name == "power_control":
        return {"shutdown": "Shut down the PC", "restart": "Restart the PC", "sleep": "Put the PC to sleep",
                "lock": "Lock the PC", "cancel_shutdown": "Cancel the scheduled shutdown"
                }.get(str(a.get("action")), "Change the PC power state")
    if tool_name == "phone_control":
        return {"push_file": "Send a file from the PC to the phone", "pull_file": "Copy a file from the phone to Downloads",
                "reboot": "Reboot the phone", "power_off": "Power off the phone"
                }.get(str(a.get("action")), "Control the phone")
    if tool_name == "lockdown_mode":
        return "Turn off Lockdown (guard) mode"
    if tool_name in ("remember", "update_user_profile"):  # N-24: show what would be saved (redacted, one line, <=200 chars)
        text = redact_secrets(_clean(a.get("text")))
        kind = "profile (replaces all)" if a.get("replace") else (_clean(a.get("kind"), 10) or "fact") if tool_name == "remember" else "profile"
        return f"Save to memory ({kind}): {text[:200]}{'…' if len(text) > 200 else ''}"
    if tool_name == "gmail_send_email":
        body = str(a.get("body") or "")
        body = "".join(c for c in body if unicodedata.category(c) != "Cf")
        return (f"Send email\nTo: {_clean(a.get('to', '?'), 200)}\nSubject: {_clean(a.get('subject', ''), 200)}\n"
                f"Body: {body[:500]}{'…' if len(body) > 500 else ''}")
    if tool_name == "gmail_trash":
        return f"Move Gmail message {str(a.get('message_id', '?'))[:40]} to Trash"
    if tool_name == "gmail_read_message":
        return f"Read Gmail message {str(a.get('message_id', '?'))[:40]}"
    if tool_name == "gmail_list_messages":
        return f"List Gmail messages (query: {str(a.get('query') or 'inbox')[:80]})"
    if tool_name == "schedule_task":
        inner = describe_action(str(a.get("action_name") or ""), a.get("action_args") or {}, "Run a tool")
        return f"Schedule for {a.get('run_at_or_delay', 'later')}: {inner}"
    if tool_name in ("terminal_execute", "claude_code_run"):
        return _command_card(tool_name, a, "Command" if tool_name == "terminal_execute" else "Coding task",
                             "Model's summary (unverified)")
    return fallback or f"Run {tool_name}"


def describe_action_ar(tool_name: str, args: Dict[str, Any], fallback: str = "") -> str:
    """Plain Arabic one-line description of a gated call (no tool names, no raw args)."""
    a = args or {}
    name, parent = _where(a.get("path") or a.get("source"))
    loc = f" من {parent}" if parent else ""
    dest_name, dest_parent = _where(a.get("destination"))
    dest = dest_parent or dest_name
    if tool_name == "file_delete":
        return f"نقل {name}{loc} إلى سلة المحذوفات"
    if tool_name == "file_write":
        return f"الكتابة في الملف {name}{loc}"
    if tool_name == "file_move":
        return f"نقل {name}{loc} إلى {dest}"
    if tool_name == "file_copy":
        return f"نسخ {name}{loc} إلى {dest}"
    if tool_name == "power_control":
        return {"shutdown": "إيقاف تشغيل الجهاز", "restart": "إعادة تشغيل الجهاز", "sleep": "وضع الجهاز في السكون",
                "lock": "قفل الجهاز", "cancel_shutdown": "إلغاء إيقاف التشغيل المجدول"
                }.get(str(a.get("action")), "تغيير حالة طاقة الجهاز")
    if tool_name == "gmail_send_email":
        return f"إرسال بريد إلكتروني إلى {a.get('to', '؟')}"
    if tool_name == "gmail_trash":
        return "نقل رسالة بريد إلى سلة المهملات"
    if tool_name in ("terminal_execute", "claude_code_run"):
        return _command_card(tool_name, a, "الأمر" if tool_name == "terminal_execute" else "المهمة", "ملخص النموذج (غير موثّق)")
    return fallback or "تنفيذ إجراء على الجهاز"


@dataclass
class ApprovalRequest:
    id: str
    tool_name: str
    args: Dict[str, Any]
    args_hash: str
    channel: str
    summary: str
    created_at: float
    expires_at: float
    approver_channels: frozenset
    status: str = PENDING
    resolved_via: Optional[str] = None
    result: Any = None
    meta: Dict[str, Any] = field(default_factory=dict)

    def public_view(self, now: float) -> Dict[str, Any]:
        return {
            "id": self.id,
            "tool": self.tool_name,
            "summary": self.summary,
            "args_preview": summarize_args(self.args),
            "args_hash": self.args_hash,
            "channel": self.channel,
            "status": self.status,
            "expires_in": max(0, int(round(self.expires_at - now))),
        }


@dataclass
class ResolveResult:
    outcome: str
    request: Optional[ApprovalRequest] = None
    attempts_left: Optional[int] = None

    @property
    def ok(self) -> bool:
        return self.outcome in (APPROVED, DENIED)


def _thread_dispatch(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, name="UltronApprovedTool", daemon=True).start()


Listener = Callable[[str, ApprovalRequest], None]


class ApprovalManager:
    """Thread-safe registry of pending approval requests."""

    def __init__(
        self,
        runner: Optional[Callable[[str, Dict[str, Any]], Any]] = None,
        ttl: float = DEFAULT_TTL,
        clock: Callable[[], float] = time.monotonic,
        dispatch: Callable[[Callable[[], None]], None] = _thread_dispatch,
        pin_hash: Optional[Callable[[], str]] = None,
    ):
        self._runner = runner
        self._ttl = float(ttl)
        self._clock = clock
        self._dispatch = dispatch
        # Read live on every call so setting/disabling the PIN needs no restart.
        self._pin_hash = pin_hash or (lambda: pin_mod.configured_hash())
        self._lock = threading.RLock()
        # Dedicated lock: PBKDF2 runs under it, so wrong-PIN floods never block approvals on self._lock.
        self._pin_lock = threading.Lock()
        self._pin_fails = 0
        self._pin_lockouts = 0
        self._pin_locked_until = 0.0
        self._trust_until = 0.0
        self._trust_hash: Optional[str] = None
        self._requests: Dict[str, ApprovalRequest] = {}
        self._listeners: List[Listener] = []
        self._sweeper: Optional[threading.Thread] = None
        self._stop = threading.Event()

    # -- wiring ---------------------------------------------------------
    def set_runner(self, runner: Callable[[str, Dict[str, Any]], Any]) -> None:
        self._runner = runner

    def add_listener(self, listener: Listener) -> None:
        """listener(event, request); event is "created", "resolved" (approved,
        denied or expired) or "executed" (approved tool finished; see request.result)."""
        self._listeners.append(listener)

    def grant_trust(self, bound_hash: Optional[str] = None) -> None:
        """Open the window; ``bound_hash`` (the approved call's args hash) limits it to that exact call."""
        secs = _trust_seconds()
        self._trust_until = self._clock() + secs if secs > 0 else 0.0
        self._trust_hash = bound_hash

    def revoke_trust(self) -> None:
        self._trust_until = 0.0
        self._trust_hash = None

    def trust_active(self, tool_name: str, tool_input: Optional[Dict[str, Any]] = None,
                     origin: str = "") -> bool:
        """True while a PIN-granted trust window is open AND the tool is in the medium-risk allow-list.

        With ``tool_input`` the window only covers the exact call that was PIN-approved; app_open never
        gets it for a path / .exe / shell (needs_approval_app_open), and a voice turn never does."""
        if not (tool_name in TRUSTED_TOOLS and self.pin_required and self._clock() < self._trust_until):
            return False
        if origin == CHANNEL_VOICE:
            return False
        if tool_input is None:
            return True  # legacy name-only check
        from src.agent.permissions import needs_approval_app_open
        if tool_name == "app_open" and needs_approval_app_open(
                str(tool_input.get("app_name") or ""), str(tool_input.get("path") or "")):
            return False
        return self._trust_hash is None or hmac.compare_digest(
            self._trust_hash, args_hash(tool_name, {k: v for k, v in tool_input.items() if not str(k).startswith("_")}))

    def check_pin(self, pin: Any, stored: Optional[str] = None) -> Tuple[bool, float]:
        """Atomic lockout check + verify + failure count. Returns (ok, seconds_locked); locked => never ok."""
        stored = stored or self._pin_hash()
        with self._pin_lock:
            now = self._clock()
            if now < self._pin_locked_until:
                return False, self._pin_locked_until - now
            if pin_mod.verify_pin(pin, stored):
                self._pin_fails = self._pin_lockouts = 0
                return True, 0.0
            self._pin_fails += 1
            if self._pin_fails >= PIN_FAIL_LIMIT:
                self._pin_fails = 0
                wait = min(PIN_LOCKOUT_BASE * 2 ** self._pin_lockouts, PIN_LOCKOUT_MAX)
                self._pin_lockouts += 1
                self._pin_locked_until = now + wait
                return False, wait
            return False, 0.0

    def _notify(self, event: str, req: ApprovalRequest) -> None:
        if event == "resolved" and req.status in (DENIED, EXPIRED):
            self.revoke_trust()  # any deny / cancel / expiry / lockout closes the window
        for listener in list(self._listeners):
            try:
                listener(event, req)
            except Exception as err:  # a broken listener must not break approvals
                logger.error("Approval listener error on %s: %s", event, type(err).__name__)

    @property
    def pin_required(self) -> bool:
        return bool(self._pin_hash())

    # -- lifecycle ------------------------------------------------------
    def create_request(self, tool_name: str, args: Dict[str, Any], channel: str, summary: str = "") -> str:
        frozen_args = copy.deepcopy(dict(args or {}))
        now = self._clock()
        req = ApprovalRequest(
            id=secrets.token_urlsafe(16),
            tool_name=tool_name,
            args=frozen_args,
            args_hash=args_hash(tool_name, frozen_args),
            channel=channel,
            summary=describe_action(tool_name, frozen_args, summary),
            created_at=now,
            expires_at=now + self._ttl,
            approver_channels=APPROVERS_BY_ORIGIN.get(channel, frozenset({CHANNEL_HUD})),
        )
        with self._lock:
            self._requests[req.id] = req
        self._notify("created", req)
        return req.id

    def get(self, request_id: str) -> Optional[ApprovalRequest]:
        with self._lock:
            return self._requests.get(request_id)

    def list_pending(self) -> List[Dict[str, Any]]:
        self.sweep()
        now = self._clock()
        with self._lock:
            pin = self.pin_required
            return [
                {**r.public_view(now), "pin_required": pin, "tainted": bool(r.meta.get("tainted")),
                 "attempts_left": MAX_PIN_ATTEMPTS - r.meta.get("pin_attempts", 0)}
                for r in self._requests.values() if r.status == PENDING
            ]

    def sweep(self) -> List[ApprovalRequest]:
        """Expire (deny) every pending request past its deadline."""
        now = self._clock()
        expired: List[ApprovalRequest] = []
        with self._lock:
            for req in self._requests.values():
                if req.status == PENDING and now >= req.expires_at:
                    req.status = EXPIRED
                    expired.append(req)
            # forget long-finished requests so the dict does not grow forever
            cutoff = now - 10 * self._ttl
            for rid in [r.id for r in self._requests.values() if r.status != PENDING and r.expires_at < cutoff]:
                del self._requests[rid]
        for req in expired:
            self._notify("resolved", req)
        return expired

    def resolve(self, request_id: str, approve: bool, via: str, expected_hash: str) -> ResolveResult:
        """Approve or deny a request. Only the first valid call has any effect."""
        if not isinstance(request_id, str) or not isinstance(expected_hash, str):
            return ResolveResult(UNKNOWN)
        self.sweep()
        with self._lock:
            req = self._requests.get(request_id)
            if req is None:
                return ResolveResult(UNKNOWN)
            if req.status == EXPIRED:
                return ResolveResult(EXPIRED, req)
            if req.status != PENDING:
                return ResolveResult(ALREADY_USED, req)
            if via not in req.approver_channels:
                return ResolveResult(FORBIDDEN_CHANNEL, req)
            if approve and self.pin_required:
                return ResolveResult(PIN_REQUIRED, req)
            if len(expected_hash) < MIN_HASH_PREFIX or not hmac.compare_digest(
                req.args_hash[: len(expected_hash)].encode(), expected_hash.encode()
            ):
                # The approver saw different args than we would run: treat as tampering.
                req.status = DENIED
                req.resolved_via = via
                outcome = HASH_MISMATCH
            else:
                req.status = APPROVED if approve else DENIED
                req.resolved_via = via
                outcome = req.status

        self._notify("resolved", req)
        if outcome == APPROVED:
            self._dispatch(lambda: self._run(req))
        return ResolveResult(outcome, req)

    def cancel(self, request_id: str, via: str) -> ResolveResult:
        """Deny a pending request (the PIN-mode replacement for the Deny button)."""
        req = self.get(request_id)
        return self.resolve(request_id, False, via, req.args_hash if req else "")

    def verify_pin_and_approve(self, request_id: str, pin: Any, via: str) -> ResolveResult:
        """Approve and run immediately if ``pin`` is right; 3 wrong PINs deny the request."""
        stored = self._pin_hash()
        if not stored:
            return ResolveResult("no_pin")
        if not isinstance(request_id, str):
            return ResolveResult(UNKNOWN)
        self.sweep()
        with self._lock:
            req = self._requests.get(request_id)
            if req is None:
                return ResolveResult(UNKNOWN)
            if req.status == EXPIRED:
                return ResolveResult(EXPIRED, req)
            if req.status != PENDING:
                return ResolveResult(ALREADY_USED, req)
            if via not in req.approver_channels:
                return ResolveResult(FORBIDDEN_CHANNEL, req)
        ok, locked_for = self.check_pin(pin, stored)  # slow PBKDF2: outside self._lock
        with self._lock:
            if req.status != PENDING:  # resolved or expired while we were hashing
                return ResolveResult(ALREADY_USED, req)
            if locked_for:
                return ResolveResult(PIN_LOCKED_OUT, req, 0)
            if ok:
                req.status, req.resolved_via = APPROVED, via
                outcome, left = APPROVED, None
            else:
                used = req.meta["pin_attempts"] = req.meta.get("pin_attempts", 0) + 1
                left = MAX_PIN_ATTEMPTS - used
                if left > 0:
                    self.revoke_trust()
                    return ResolveResult(WRONG_PIN, req, left)
                req.status, req.resolved_via = DENIED, via
                outcome = LOCKED
        if outcome == APPROVED and req.tool_name in TRUSTED_TOOLS:
            self.grant_trust(req.args_hash)
        self._notify("resolved", req)
        if outcome == APPROVED:
            self._dispatch(lambda: self._run(req))
        return ResolveResult(outcome, req, left)

    def _run(self, req: ApprovalRequest) -> None:
        # Defence in depth: the stored args must still match the approved hash.
        if args_hash(req.tool_name, req.args) != req.args_hash or self._runner is None:
            req.result = None
            req.meta["run_error"] = "integrity check failed" if self._runner else "no runner"
        else:
            try:
                req.result = self._runner(req.tool_name, copy.deepcopy(req.args))
            except Exception as err:
                req.meta["run_error"] = str(err)
        self._notify("executed", req)

    # -- background expiry ------------------------------------------------
    def start_sweeper(self, interval: float = 5.0) -> None:
        if self._sweeper is not None:
            return

        def _loop():
            while not self._stop.wait(interval):
                try:
                    self.sweep()
                except Exception as err:
                    logger.error("Approval sweep error: %s", type(err).__name__)

        self._sweeper = threading.Thread(target=_loop, name="UltronApprovalSweeper", daemon=True)
        self._sweeper.start()

    def stop(self) -> None:
        self._stop.set()
