"""Ultron Sci-Fi Radar HUD Web Server & Standalone Desktop Window Host.

Security model (audit S1/S2):
- A random per-launch token is embedded only in the served HUD page and must be
  sent as X-HUD-Token on every API call (constant-time compared).
- Host must be 127.0.0.1:<port> / localhost:<port>; Origin, when present, must
  be the HUD's own origin. No CORS headers are ever sent.
- State-changing JSON endpoints require Content-Type: application/json.
"""
import re
import sys
import hmac
import json
import logging
import secrets
import socket
import sqlite3
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Optional, Callable, Any, Dict, List

from flask import Flask, send_from_directory, Response, request, jsonify

from src.config.log import get_logger, redact_secrets, setup_logging
from src.config.settings import (
    PROVIDER_ENV, get_active_config_dict, get_config_value, get_provider_config, is_masked_key, save_ai_config, update_env_file,
)
from src.security import pin as pin_mod
from src.agent.approvals import ApprovalManager
from src.services.openai_compat import OpenAICompatClient, private_target_error, validate_base_url
from src.config.health import check_config, lang_from_setting
from src.config.version import __version__
from src.services.service_health import approval_view, effective_phase, get_services
from src.services import memory_service, piper_voices
from src.services.hud_status import (
    clear_hud_logs, get_hud_status, get_mic_level, get_system_metrics, push_hud_toast, update_hud_status,
)

logger = get_logger("hud")

# Frozen: assets live under sys._MEIPASS (<bundle>/_internal), not necessarily beside this module.
BASE_DIR = Path(getattr(sys, "_MEIPASS", None) or Path(__file__).resolve().parent)
UI_DIR = BASE_DIR / "ui"

# Per-launch secret, delivered only inside the served index.html.
_HUD_TOKEN: str = secrets.token_urlsafe(32)
_BOOT_NONCE: Optional[str] = secrets.token_urlsafe(16)  # R-2: single-use; the only secret put on a command line
_BOOT_LOCK = threading.Lock()
# Port the server is bound to; set by start_hud_server (used for Host checks).
_HUD_PORT: int = 5000
# Phone remote (opt-in via ALTRON_REMOTE_ENABLED): its own per-launch token, never the HUD token.
_REMOTE_TOKEN: str = secrets.token_urlsafe(24)
_REMOTE_ON: bool = False
_LAN_IP: str = "127.0.0.1"
_REMOTE_PATHS = {"/remote", "/remote/status", "/remote/command", "/remote/approvals", "/remote/approve"}
_LOOPBACK = {"127.0.0.1", "::1"}

_API_PATHS = {"/status", "/status.json", "/config", "/test_config", "/command", "/clear_logs",
              "/approvals", "/approve", "/config/pin", "/memories", "/memories/change", "/reveal", "/remote_qr",
              "/history", "/level", "/listen"}
_JSON_ONLY_PATHS = {"/command", "/config", "/test_config", "/approve", "/config/pin", "/memories", "/memories/change",
                    "/reveal", "/listen"}
_CONFIG_FIELDS = {"api_key", "model", "language", "provider", "base_url"}

# Registered callbacks
_COMMAND_HANDLER: Optional[Callable[[str], None]] = None
_CONFIG_UPDATED_CALLBACK: Optional[Callable[[Dict[str, Any]], None]] = None
# "telegram" / "microphone" / "listen" -> zero-arg callbacks the orchestrator registers.
_SETTINGS_HOOKS: Dict[str, Callable[[], None]] = {}
# ApprovalManager (src.agent.approvals) used by /approvals and /approve.
_APPROVAL_MANAGER: Any = None


def set_approval_manager(manager: Any) -> None:
    """Register the ApprovalManager whose pending requests the HUD can resolve."""
    global _APPROVAL_MANAGER
    _APPROVAL_MANAGER = manager


def set_command_handler(handler: Callable[[str], None]) -> None:
    """Register callback to handle interactive commands submitted from HUD."""
    global _COMMAND_HANDLER
    _COMMAND_HANDLER = handler


def set_config_updated_callback(cb: Callable[[Dict[str, Any]], None]) -> None:
    """Register callback triggered when AI configuration is updated via HUD modal."""
    global _CONFIG_UPDATED_CALLBACK
    _CONFIG_UPDATED_CALLBACK = cb


def set_settings_hook(name: str, hook: Callable[[], None]) -> None:
    """Register how the orchestrator applies a saved setting ('telegram', 'microphone') without a restart."""
    _SETTINGS_HOOKS[name] = hook


def _fire_hook(name: str) -> None:
    hook = _SETTINGS_HOOKS.get(name)
    if hook:
        try:
            hook()
        except Exception:
            logger.exception("Settings hook %s failed", name)


def get_active_config() -> Dict[str, Any]:
    """Retrieve current AI configuration with masked API key."""
    return get_active_config_dict()


def _get_status_payload_str() -> str:
    """Retrieve JSON string with status and live hardware metrics."""
    data = get_hud_status()
    # Enrich with active AI configuration
    cfg = get_active_config()
    data["ai_config"] = cfg
    pending = _APPROVAL_MANAGER.list_pending() if _APPROVAL_MANAGER is not None else []
    data["phase"] = effective_phase(data.get("phase", "idle"), pending)
    data["approval"] = approval_view(pending)
    data["services"] = get_services()
    data["health"] = [i.to_dict() for i in check_config()]
    data["version"] = __version__
    data["voice"] = piper_voices.voice_label(lang_from_setting())
    return json.dumps(data, ensure_ascii=False)


# --- Flask application ---
# Flask is a hard requirement (requirements.txt): there is exactly one, hardened
# request path and no http.server fallback.
flask_app = Flask(__name__, static_folder=None)


def _allowed_hosts() -> set:
    hosts = {f"127.0.0.1:{_HUD_PORT}", f"localhost:{_HUD_PORT}"}
    if _REMOTE_ON:
        hosts.add(f"{_LAN_IP}:{_HUD_PORT}")
    return hosts


def _error(code: int, message: str) -> Response:
    resp = jsonify({"error": message})
    resp.status_code = code
    return resp


def _is_api_path() -> bool:
    return request.path in _API_PATHS or request.path.startswith(("/memories/", "/scheduled", "/gmail/", "/settings"))


@flask_app.before_request
def _enforce_hud_security():
    """Host / Origin / token / content-type gate applied to every request."""
    host = request.headers.get("Host", "").lower()
    if host not in _allowed_hosts():
        return _error(403, "forbidden host")

    origin = request.headers.get("Origin")
    if origin is not None and origin.lower() != f"http://{host}":
        return _error(403, "forbidden origin")

    is_remote = _REMOTE_ON and request.path in _REMOTE_PATHS
    # LAN peers may only reach the token-gated /remote* routes, never the HUD API or static files.
    if request.remote_addr not in _LOOPBACK and not is_remote:
        return _error(403, "forbidden")
    if is_remote:
        supplied = request.headers.get("X-Remote-Token") or (request.args.get("token", "") if request.path == "/remote" else "")
        if not hmac.compare_digest(supplied.encode("utf-8"), _REMOTE_TOKEN.encode("utf-8")):
            return _error(401, "missing or invalid remote token")
        if request.method == "POST" and request.mimetype != "application/json":
            return _error(415, "Content-Type must be application/json")
        return None

    if _is_api_path():
        supplied = request.headers.get("X-HUD-Token", "")
        if not hmac.compare_digest(supplied.encode("utf-8"), _HUD_TOKEN.encode("utf-8")):
            return _error(401, "missing or invalid HUD token")
        if (
            request.method == "POST"
            and (request.path in _JSON_ONLY_PATHS or request.path.startswith("/settings/"))
            and request.mimetype != "application/json"
        ):
            return _error(415, "Content-Type must be application/json")
    return None


@flask_app.after_request
def _security_headers(resp: Response) -> Response:
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"  # the remote token travels in the QR URL
    resp.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    if _is_api_path() or request.path in _REMOTE_PATHS:
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


def _json_object() -> Optional[Dict[str, Any]]:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else None


def _validate_config_payload(data: Dict[str, Any]) -> Optional[str]:
    """Return an error message, or None if the payload is acceptable."""
    unknown = set(data) - _CONFIG_FIELDS
    if unknown:
        return f"unsupported field(s): {', '.join(sorted(unknown))}"
    for key in _CONFIG_FIELDS:
        value = data.get(key, "")
        if not isinstance(value, str):
            return f"{key} must be a string"
        if "\r" in value or "\n" in value:
            return f"{key} must not contain line breaks"
    api_key = data.get("api_key", "")
    # Masked/empty values mean "keep the stored key"; anything else must be a real key.
    if not is_masked_key(api_key):
        if not api_key.isascii() or any(c.isspace() for c in api_key.strip()):
            return "api_key must contain only ASCII characters and no whitespace"
    provider = data.get("provider")
    if provider is not None and provider not in PROVIDER_ENV:
        return f"unknown provider: {provider}"
    if provider == "custom" and not data.get("model", "").strip():
        return "model is required for the custom provider"
    url = data.get("base_url", "").strip()
    # S2: Ollama loopback only; custom https (or loopback http). Other providers have fixed endpoints.
    if provider in ("ollama", "custom") and (url or provider == "custom"):
        return validate_base_url(provider, url)
    return None


@flask_app.route("/")
@flask_app.route("/index.html")
def index():
    html = (UI_DIR / "index.html").read_text(encoding="utf-8")
    # M-5: the token is never served; the launcher passes it in the URL fragment (not sent to the server).
    resp = Response(html, mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@flask_app.route("/<path:filename>")
def static_files(filename):
    return send_from_directory(UI_DIR, filename)


@flask_app.route("/status")
@flask_app.route("/status.json")
def status_route():
    return Response(_get_status_payload_str(), mimetype="application/json")


@flask_app.route("/config", methods=["GET", "POST"])
def config_route():
    if request.method == "GET":
        return jsonify(get_active_config())

    data = _json_object()
    if data is None:
        return _error(400, "body must be a JSON object")
    if denied := _settings_pin_error(data):  # A-9: pops `pin` before validation
        return denied
    problem = _validate_config_payload(data)
    if problem:
        return _error(400, problem)

    try:
        save_ai_config(
            model=data.get("model", ""),
            api_key=data.get("api_key", "").strip(),
            language=data.get("language", "English"),
            provider=data.get("provider"),
            base_url=data.get("base_url"),
        )
    except OSError:
        return _error(500, "could not write settings to .env")

    updated = get_active_config()
    if _CONFIG_UPDATED_CALLBACK:
        try:
            _CONFIG_UPDATED_CALLBACK(updated)
        except Exception:
            logger.exception("Config-updated callback failed")
    return jsonify(updated)


@flask_app.route("/test_config", methods=["POST"])
def test_config_route():
    data = _json_object()
    if data is None:
        return _error(400, "body must be a JSON object")
    if data.get("provider") == "custom" and (denied := _settings_pin_error(data)):  # A-9: custom endpoints get the stored key
        return denied
    data.pop("pin", None)
    problem = _validate_config_payload(data)
    if problem:
        return _error(400, problem)

    provider = data.get("provider") or "anthropic"
    stored = get_provider_config(provider)
    model = data.get("model", "").strip() or stored["model"]
    api_key = data.get("api_key", "").strip()
    # Masked or empty key: test the stored one for THIS provider (canonical precedence, settings.py).
    supplied_url = data.get("base_url", "").strip()
    if is_masked_key(api_key):
        # M-7: a stored custom key is only ever sent to the stored base_url.
        if provider == "custom" and supplied_url.rstrip("/") != (stored["base_url"] or "").rstrip("/"):
            return _error(400, "re-enter the API key to test a different base URL")
        api_key = stored["api_key"]
    if provider == "custom":
        ssrf = private_target_error(supplied_url or stored["base_url"])
        if ssrf:
            return _error(400, ssrf)

    try:
        if provider == "anthropic":
            from src.services.ai_client import AIClient
            test_client = AIClient(api_key=api_key, model=model, timeout=6.0)
        else:
            base_url = data.get("base_url", "").strip() or stored["base_url"]
            test_client = OpenAICompatClient(provider, base_url, api_key, model, timeout=6.0)
        ok, msg = test_client.test_connection()
        return jsonify({"ok": ok, "message": msg})
    except Exception as e:
        logger.warning("Connection test failed: %s", type(e).__name__)
        return jsonify({"ok": False, "message": redact_secrets(e, api_key)})


@flask_app.route("/command", methods=["POST"])
def command_route():
    data = _json_object()
    if data is None:
        return _error(400, "body must be a JSON object")
    cmd = data.get("command", "")
    if not isinstance(cmd, str):
        return _error(400, "command must be a string")
    cmd = cmd.strip()

    if cmd and _COMMAND_HANDLER:
        threading.Thread(target=_COMMAND_HANDLER, args=(cmd,), daemon=True).start()
    return jsonify({"status": "ok", "command": cmd})


@flask_app.route("/listen", methods=["POST"])
def listen_route():
    """The HUD mic button: same as pressing Alt+R."""
    _fire_hook("listen")
    return jsonify({"status": "ok"})


@flask_app.route("/level")
def level_route():
    return jsonify({"level": get_mic_level()})


@flask_app.route("/history")
def history_route():
    """Archived turns for the conversation tabs, newest first (redacted when they were stored)."""
    days = {"today": 0, "week": 6}.get(request.args.get("range", ""))
    since = "" if days is None else (date.today() - timedelta(days=days)).isoformat()
    return jsonify({"turns": memory_service.recent(request.args.get("q", "")[:200], since=since)})


# --- Phone remote (opt-in): token-gated, reuses the HUD command/approval handlers ---
@flask_app.route("/remote")
def remote_page():
    html = (UI_DIR / "remote.html").read_text(encoding="utf-8")
    return Response(html, mimetype="text/html")


@flask_app.route("/remote/status")
def remote_status_route():
    data = get_hud_status()
    pending = _APPROVAL_MANAGER.list_pending() if _APPROVAL_MANAGER is not None else []
    m = get_system_metrics()  # read-only whitelist: no paths, hostnames or process info
    stats = {k: m.get(k) for k in ("cpu_percent", "ram_percent", "battery_percent", "battery_plugged", "net_online")}
    return jsonify({"phase": effective_phase(data.get("phase", "idle"), pending),
                    "logs": data.get("logs", [])[-30:], "stats": stats})


@flask_app.route("/remote/command", methods=["POST"])
def remote_command_route():
    return command_route()


@flask_app.route("/remote/approvals")
def remote_approvals_route():
    return approvals_route()


@flask_app.route("/remote/approve", methods=["POST"])
def remote_approve_route():
    data = _json_object() or {}
    if "pin" not in data:  # a token alone must never approve: PIN only
        return _error(403, "approving from the phone requires the PIN")
    return approve_route()


@flask_app.route("/remote_qr")
def remote_qr_route():
    """Desktop HUD only (HUD token + loopback): the phone URL and its offline QR code."""
    if not _REMOTE_ON:
        return jsonify({"enabled": False})
    from src.services.remote_access import qr_data_uri
    url = f"http://{_LAN_IP}:{_HUD_PORT}/remote?token={_REMOTE_TOKEN}"
    return jsonify({"enabled": True, "url": url, "qr": qr_data_uri(url)})


@flask_app.route("/clear_logs", methods=["POST"])
def clear_logs_route():
    clear_hud_logs()
    return jsonify({"status": "ok"})


@flask_app.route("/approvals", methods=["GET"])
def approvals_route():
    pending = _APPROVAL_MANAGER.list_pending() if _APPROVAL_MANAGER is not None else []
    return jsonify({"pending": pending})


# outcome -> HTTP status for POST /approve
_APPROVE_STATUS = {
    "approved": 200, "denied": 200,
    "expired": 409, "already_used": 409,
    "hash_mismatch": 409, "forbidden_channel": 403, "unknown": 404,
    "pin_required": 428, "wrong_pin": 403, "pin_locked": 429, "locked": 423, "no_pin": 409,
    "config_unreadable": 503,
}
_ENV_UNREADABLE = "Refused: the settings file (.env) cannot be read right now. Close any program using it, then try again."


def _approve_response(outcome: str, **extra) -> Response:
    if outcome == "config_unreadable":
        push_hud_toast(_ENV_UNREADABLE)  # the HUD page does not show /approve errors itself
    resp = jsonify({"status": outcome, **extra})
    resp.status_code = _APPROVE_STATUS.get(outcome, 400)
    return resp


@flask_app.route("/approve", methods=["POST"])
def approve_route():
    if _APPROVAL_MANAGER is None:
        return _error(503, "approvals are not available")
    data = _json_object()
    if data is None:
        return _error(400, "body must be a JSON object")
    if set(data) - {"id", "decision", "args_hash", "pin"}:
        return _error(400, "unsupported field(s)")
    if "pin" in data:  # PIN mode: a correct PIN approves and runs immediately
        if not isinstance(data.get("id"), str) or not isinstance(data["pin"], str):
            return _error(400, "id and pin must be strings")
        result = _APPROVAL_MANAGER.verify_pin_and_approve(data["id"], data["pin"], via="hud")
        return _approve_response(result.outcome, attempts_left=result.attempts_left)
    req_id, decision, digest = data.get("id"), data.get("decision"), data.get("args_hash")
    if not isinstance(req_id, str) or not isinstance(digest, str) or decision not in ("approve", "deny"):
        return _error(400, "id and args_hash must be strings; decision must be 'approve' or 'deny'")

    result = _APPROVAL_MANAGER.resolve(req_id, approve=(decision == "approve"), via="hud", expected_hash=digest)
    return _approve_response(result.outcome)


@flask_app.route("/reveal", methods=["POST"])
def reveal_route():
    """One-shot pop of a secret (Wi-Fi password) the user asked to see; token-protected like every API path."""
    from src.services import secret_reveal
    return jsonify({"reveal": secret_reveal.take()})


_SECRET_REFUSED = "That looks like a secret (a password, PIN, key or token), so it was not saved."


def _routines_view() -> List[Dict[str, Any]]:
    from src.services import routines
    out = []
    for name, saved in sorted(routines.list_routines().items()):
        try:
            steps = routines.clean_steps(saved)
        except routines.RoutineError:  # damaged by hand: still listed, so it can be deleted
            steps = []
        out.append({"name": name, "steps": [
            {"type": s["type"], "value": redact_secrets(s[routines.STEP_TYPES[s["type"]]])} for s in steps]})
    return out


def _recipes_view() -> List[Dict[str, Any]]:
    from src.agent.approvals import recipe_step
    from src.services import recipes
    return [{"name": name, "steps": [{"tool": str(s.get("tool")), "value": recipe_step(s)} for s in (steps if isinstance(steps, list) else [])
                                     if isinstance(s, dict)]} for name, steps in sorted(recipes.list_recipes().items())]


def _saved_items() -> Dict[str, Any]:
    """Everything the Memories window lists; None for a store that cannot be read now, so it does not hide the others."""
    from src.agent import memory_store
    from src.services import habit_tracker, user_profile
    out: Dict[str, Any] = {}
    for name, read in (("memories", lambda: memory_store.get_store().list(1000)), ("profile", user_profile.shown_lines),
                       ("habits", lambda: habit_tracker.get_habits(habit_tracker.MAX_HABITS)), ("routines", _routines_view),
                       ("recipes", _recipes_view)):
        try:
            out[name] = read()
        except Exception as err:
            logger.warning("Could not read the saved %s: %s", name, type(err).__name__)
            out[name] = None
    return out


@flask_app.route("/memories", methods=["GET", "POST"])
def memories_route():
    if request.method == "GET":
        return jsonify(_saved_items())
    from src.agent import memory_store
    data = _json_object()
    if data is None or set(data) - {"kind", "text"}:
        return _error(400, "body must be a JSON object with kind and text")
    kind, text = data.get("kind", "fact"), data.get("text")
    if kind not in ("pref", "fact") or not isinstance(text, str) or not text.strip():
        return _error(400, "kind must be 'pref' or 'fact'; text must be a non-empty string")
    if memory_store.looks_secret(text):
        return _error(400, _SECRET_REFUSED)
    mem_id = memory_store.get_store().add(kind, text, "hud")
    if mem_id is None:
        return _error(400, "nothing memorable in that text")
    return jsonify({"status": "ok", "id": mem_id})


def _change_saved(store: str, old: str, text: str, item_id: Any, routine: Any) -> bool:
    """Edit one saved item, or delete it when ``text`` is empty. False when it no longer is what the page showed."""
    from src.agent import memory_store
    from src.services import habit_tracker, recipes, routines, user_profile
    if store == "recipe":
        return recipes.delete(old)
    if store == "memory":
        memories = memory_store.get_store()
        return memories.update(item_id, old, text, "hud") if text else memories.delete(item_id, old)
    if store == "profile":
        return user_profile.change_line(old, text)
    if store == "habit":
        return habit_tracker.change_habit(old, text)
    if store == "routine":
        return routines.rename_routine(old, text) if text else routines.delete_routine(old)
    from src.agent.tools.apps import edit_routine_step
    return edit_routine_step(routine, item_id, old, text)


@flask_app.route("/memories/change", methods=["POST"])
def memory_change_route():
    """Edit or delete one item of the Memories window. ``old`` is its text as the page showed it. Texts are never logged or echoed."""
    from src.agent import memory_store
    data = _json_object()
    if data is None or set(data) - {"store", "action", "id", "routine", "old", "text"}:
        return _error(400, "invalid request")
    store, action, old, item_id = data.get("store"), data.get("action"), data.get("old"), data.get("id")
    if (store not in ("memory", "profile", "habit", "routine", "step", "recipe") or not isinstance(old, str) or not old
            or action not in {"step": ("edit",), "recipe": ("delete",)}.get(store, ("edit", "delete"))
            or (store in ("memory", "step") and not (type(item_id) is int and 0 <= item_id < 2 ** 63))
            or (store == "step" and not isinstance(data.get("routine"), str))):
        return _error(400, "invalid request")
    text = ""
    if action == "edit":
        text = data.get("text")
        if not isinstance(text, str) or not text.strip():
            return _error(400, "The new text cannot be empty.")
        text = text.strip() if store == "step" else " ".join(text.split())  # a path may hold two spaces
        if memory_store.looks_secret(text):
            return _error(400, _SECRET_REFUSED)
    try:
        done = _change_saved(store, old, text, item_id, data.get("routine"))
    except (OSError, UnicodeError, sqlite3.Error) as err:
        logger.warning("Memories window: %s of a %s failed: %s", action, store, type(err).__name__)
        return _error(500, "Not saved: the file is in use or cannot be read. Try again in a moment.")
    except ValueError as err:  # a rule of that store, in its own words
        return _error(400, str(err))
    if not done:
        return _error(404, "Nothing was changed: this item was changed or removed in the meantime.")
    logger.info("Memories window: %s of a %s", action, store)
    return jsonify({"status": "ok"})


@flask_app.route("/memories/<int:mem_id>", methods=["DELETE"])
def memory_delete_route(mem_id: int):
    from src.agent import memory_store
    if not memory_store.get_store().delete(mem_id):
        return _error(404, "unknown memory")
    return jsonify({"status": "ok"})


@flask_app.route("/scheduled", methods=["GET"])
def scheduled_route():
    from src.services.scheduler import get_scheduler
    return jsonify({"tasks": get_scheduler().list_pending()})


@flask_app.route("/scheduled/<int:task_id>", methods=["DELETE"])
def scheduled_delete_route(task_id: int):
    from src.services.scheduler import get_scheduler
    if not get_scheduler().cancel(task_id):
        return _error(404, "unknown or already finished task")
    return jsonify({"status": "ok"})


_FALLBACK_PIN_GATE = ApprovalManager()  # only used when no manager is wired (tests)


@flask_app.route("/config/pin", methods=["POST"])
def config_pin_route():
    """Set / change / disable the approval PIN. Payloads are never logged or echoed."""
    data = _json_object()
    if data is None:
        return _error(400, "body must be a JSON object")
    action = data.get("action")
    current, new = data.get("current_pin", ""), data.get("new_pin", "")
    if set(data) - {"action", "current_pin", "new_pin"} or action not in ("set", "change", "disable")             or not isinstance(current, str) or not isinstance(new, str):
        return _error(400, "invalid request")

    stored = pin_mod.configured_hash()
    if stored == pin_mod.UNREADABLE:
        return _error(503, _ENV_UNREADABLE)
    if (action == "set") == bool(stored):
        return _error(409, "a PIN is already set" if stored else "no PIN is set")
    if action in ("set", "change") and not pin_mod.valid_pin_format(new):
        return _error(400, f"PIN must be {pin_mod.PIN_MIN_LEN}-{pin_mod.PIN_MAX_LEN} printable characters")
    if action != "set":
        ok, locked_for = (_APPROVAL_MANAGER or _FALLBACK_PIN_GATE).check_pin(current, stored)  # shared global lockout
        if locked_for:
            return _error(429, f"too many wrong PINs, try again in {int(locked_for) + 1} s")
        if not ok:
            return _error(403, "wrong current PIN")

    try:
        update_env_file({"APPROVAL_PIN_HASH": None if action == "disable" else pin_mod.hash_pin(new)})
    except OSError:
        return _error(500, "could not write settings to .env")
    return jsonify({"status": "ok", "pin_enabled": action != "disable"})


# --- Settings: Telegram, microphone, permissions, start with Windows ---
_TG_TOKEN_RE = re.compile(r"^\d{3,}:[A-Za-z0-9_-]{20,}$")
_TG_CHAT_RE = re.compile(r"^-?\d{1,20}$")


def _telegram_view() -> Dict[str, Any]:
    """Never contains the token, only whether one is saved."""
    from src.services import telegram_service
    token, chat = telegram_service.resolve_credentials()
    return {"token_saved": bool(token), "chat_id": chat, "state": telegram_service.polling_state(),
            "warning": telegram_service.owner_config_error(chat, get_config_value("TELEGRAM_OWNER_USER_ID"))}


def _settings_view() -> Dict[str, Any]:
    from src.config import capabilities
    from src.services import startup
    return {"telegram": _telegram_view(), "permissions": capabilities.get_all(),
            "permissions_error": capabilities.settings_error(),
            "startup": {"supported": startup.supported(), "enabled": startup.is_enabled()}}


@flask_app.route("/session", methods=["POST"])
def session_route():
    """Swap the single-use boot nonce for the HUD token (Host/Origin checks still apply)."""
    global _BOOT_NONCE
    data = _json_object() if request.mimetype == "application/json" else None
    nonce = data.get("nonce") if data else None
    with _BOOT_LOCK:
        if (isinstance(nonce, str) and _BOOT_NONCE
                and hmac.compare_digest(nonce.encode("utf-8"), _BOOT_NONCE.encode("utf-8"))):
            _BOOT_NONCE = None
            return jsonify({"token": _HUD_TOKEN})
    return _error(403, "invalid or used nonce")


def _settings_pin_error(data: Dict[str, Any]) -> Optional[Response]:
    """R-3: with an approval PIN set, security-relevant settings changes need it (shared lockout).
    Always removes `pin` from `data`; returns an error response, or None when allowed."""
    pin = data.pop("pin", "")
    stored = pin_mod.configured_hash()
    if not stored:
        return None
    if stored == pin_mod.UNREADABLE:
        return _error(503, _ENV_UNREADABLE)
    if not isinstance(pin, str) or not pin:
        return _error(428, "PIN required")
    ok, locked_for = (_APPROVAL_MANAGER or _FALLBACK_PIN_GATE).check_pin(pin, stored)
    if locked_for:
        return _error(429, f"too many wrong PINs, try again in {int(locked_for) + 1} s")
    return None if ok else _error(403, "wrong PIN")


@flask_app.route("/settings", methods=["GET"])
def settings_route():
    return jsonify(_settings_view())


@flask_app.route("/settings/telegram", methods=["POST"])
def settings_telegram_route():
    from src.services.telegram_service import TelegramBotApi, resolve_credentials, send_telegram_message
    data = _json_object()
    if data is None or set(data) - {"action", "bot_token", "chat_id", "pin"}:
        return _error(400, "invalid request")
    action, token, chat = data.get("action"), data.get("bot_token", ""), data.get("chat_id", "")
    if action not in ("save", "test", "disconnect") or not isinstance(token, str) or not isinstance(chat, str):
        return _error(400, "invalid request")
    if action != "test" and (denied := _settings_pin_error(data)):  # test changes nothing
        return denied

    if action == "disconnect":
        try:
            update_env_file({"TELEGRAM_BOT_TOKEN": None, "TELEGRAM_CHAT_ID": None})
        except OSError:
            return _error(500, "could not write settings to .env")
        _fire_hook("telegram")
        return jsonify({"ok": True, "telegram": _telegram_view()})

    token, chat = token.strip(), chat.strip()
    stored_token, stored_chat = resolve_credentials()
    if is_masked_key(token):  # empty / masked: keep the saved token
        token = stored_token
    chat = chat or stored_chat
    if not _TG_TOKEN_RE.match(token):
        return _error(400, "Bot Token looks invalid (expected 123456789:AA...)")
    if not _TG_CHAT_RE.match(chat):
        return _error(400, "Chat ID must be a number (a group id starts with -)")

    if action == "test":
        me = TelegramBotApi(token, timeout=8.0).call("getMe", {})
        if not me.get("ok"):
            return jsonify({"ok": False, "message": "Telegram rejected the token or could not be reached."})
        name = (me.get("result") or {}).get("username", "bot")
        sent = send_telegram_message("Ultron test message: Telegram is connected.", token=token, chat_id=chat)
        msg = (f"Connected as @{name}; test message sent." if sent else
               f"Token is valid (@{name}) but the test message failed: check the Chat ID and press Start in the bot chat.")
        return jsonify({"ok": bool(sent), "message": msg})

    try:
        update_env_file({"TELEGRAM_BOT_TOKEN": token, "TELEGRAM_CHAT_ID": chat})
    except OSError:
        return _error(500, "could not write settings to .env")
    _fire_hook("telegram")
    return jsonify({"ok": True, "telegram": _telegram_view()})


@flask_app.route("/settings/microphones", methods=["GET"])
def settings_microphones_route():
    from src.services.voice_service import list_microphones
    return jsonify(list_microphones())


@flask_app.route("/settings/microphone", methods=["POST"])
def settings_microphone_route():
    from src.services.voice_service import list_microphones
    data = _json_object()
    if data is None or set(data) != {"device"} or not isinstance(data["device"], str):
        return _error(400, "device must be a string ('' = system default)")
    device = data["device"].strip()
    if device and device not in {d["name"] for d in list_microphones()["devices"]}:
        return _error(400, "unknown microphone")
    try:
        update_env_file({"ALTRON_MIC_DEVICE": device or None})
    except (OSError, ValueError):
        return _error(500, "could not write settings to .env")
    _fire_hook("microphone")
    return jsonify({"ok": True, "saved": device})


@flask_app.route("/settings/permissions", methods=["POST"])
def settings_permissions_route():
    from src.config import capabilities
    data = _json_object()
    pin = (data or {}).get("pin", "")
    body = {k: v for k, v in (data or {}).items() if k != "pin"}
    if (data is None or not body or set(body) - set(capabilities.CAPABILITIES)
            or not all(isinstance(v, bool) for v in body.values())):
        return _error(400, "body must map camera/microphone/files/keyboard to true or false")
    if problem := capabilities.settings_error():  # nothing can be saved without dropping the other settings
        return _error(503, problem)
    if any(body.values()) and (denied := _settings_pin_error({"pin": pin})):  # only switching ON needs the PIN
        return denied
    data = body
    try:
        capabilities.set_enabled(data)
    except OSError:
        return _error(500, "could not write settings to .env")
    if data.get("camera") is False:  # OFF takes effect immediately: release the webcam now
        from src.services.camera_service import get_camera_service
        get_camera_service().stop()
    return jsonify({"permissions": capabilities.get_all()})


@flask_app.route("/settings/startup", methods=["POST"])
def settings_startup_route():
    from src.services import startup
    data = _json_object()
    if data is None or set(data) - {"enabled", "pin"} or not isinstance(data.get("enabled"), bool):
        return _error(400, "enabled must be true or false")
    if data["enabled"] and (denied := _settings_pin_error(data)):  # only enabling needs the PIN
        return denied
    try:
        startup.set_enabled(data["enabled"])
    except OSError as err:
        return _error(500, f"could not change the startup setting: {type(err).__name__}")
    return jsonify({"supported": startup.supported(), "enabled": startup.is_enabled()})


def _is_port_in_use(host: str, port: int) -> bool:
    """Check if a TCP port is currently in use."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.4)
            return s.connect_ex((host, port)) == 0
    except OSError as err:
        logger.debug("Port probe %s:%s failed: %s", host, port, err)
        return False


_SERVER: Any = None
_SERVER_THREAD: Optional[threading.Thread] = None


def stop_hud_server(grace: float = 2.0, timeout: float = 5.0) -> None:
    """Flag the HUD offline, give open tabs `grace` seconds to see it and close, then
    stop the HTTP server and release the port. Safe to call more than once."""
    global _SERVER, _SERVER_THREAD
    update_hud_status(state="Offline")
    server, thread = _SERVER, _SERVER_THREAD
    _SERVER = _SERVER_THREAD = None
    if server is None:
        return
    if grace > 0:
        time.sleep(grace)
    try:
        server.shutdown()
        server.server_close()
    except Exception as err:
        logger.warning("HUD server did not stop cleanly: %s", err)
    if thread is not None and thread.is_alive():
        thread.join(timeout)
    logger.info("HUD server stopped.")


def start_hud_server(
    host: str = "127.0.0.1",
    port: int = 5000,
    command_handler: Optional[Callable[[str], None]] = None,
    on_config_updated: Optional[Callable[[Dict[str, Any]], None]] = None,
    approval_manager: Any = None,
) -> threading.Thread:
    """Start the Ultron HUD server in a background daemon thread with safe port fallback."""
    if command_handler:
        set_command_handler(command_handler)
    if approval_manager is not None:
        set_approval_manager(approval_manager)
    if on_config_updated:
        set_config_updated_callback(on_config_updated)

    global _HUD_PORT
    actual_port = port
    global _REMOTE_ON, _LAN_IP
    from src.services.remote_access import lan_ip, remote_enabled
    if _is_port_in_use(host, actual_port):
        fallback_port = actual_port + 1
        logger.warning("Port %d is already in use; falling back to port %d", actual_port, fallback_port)
        actual_port = fallback_port
    _HUD_PORT = actual_port
    if host == "127.0.0.1" and remote_enabled():
        _REMOTE_ON, _LAN_IP, host = True, lan_ip(), "0.0.0.0"
        logger.info("Phone remote enabled: HUD listens on the LAN (token-gated /remote only)")

    global _SERVER, _SERVER_THREAD
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    from werkzeug.serving import make_server

    _SERVER = make_server(host, actual_port, flask_app, threaded=True)

    def _run():
        try:
            _SERVER.serve_forever()
        except Exception:
            logger.exception("HUD server loop failed")

    thread = threading.Thread(target=_run, name="UltronHUDServer", daemon=True)
    _SERVER_THREAD = thread
    thread.start()

    logger.info("Radar interface online at http://%s:%d", host, actual_port)
    return thread


if __name__ == "__main__":
    setup_logging()
    server_thread = start_hud_server(host="127.0.0.1", port=5000)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        logger.info("Server stopped by user")
