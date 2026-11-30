"""Live service/hardware summary and effective phase for the HUD status payload."""
from typing import Any, Dict, List

from src.config.settings import PROVIDER_ENV, get_active_provider, get_config_value, get_provider_config

PHASES = ("idle", "listening", "thinking", "executing_tool", "awaiting_approval", "error")


def effective_phase(stored: str, pending: List[Dict[str, Any]]) -> str:
    """Pending approvals always win; a stale awaiting_approval with none pending is idle."""
    if pending:
        return "awaiting_approval"
    return "idle" if stored == "awaiting_approval" or stored not in PHASES else stored


def approval_view(pending: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Oldest pending request as the HUD prompt (summary only, never raw args)."""
    if not pending:
        return {}
    r = pending[0]
    return {"id": r["id"], "tool": r["tool"], "summary": r["summary"], "tainted": bool(r.get("tainted")),
            "pin_required": bool(r.get("pin_required")), "expires_in": r.get("expires_in"),
            "channel": r.get("channel"), "count": len(pending)}


def get_services() -> Dict[str, Dict[str, str]]:
    """Per-service state; each probe is cheap and failure-isolated."""
    out: Dict[str, Dict[str, str]] = {}
    prov = get_active_provider()
    keyed = bool(PROVIDER_ENV[prov]["key"])
    ok = not keyed or bool(get_provider_config(prov)["api_key"])
    out["ai"] = {"state": "configured" if ok else "missing_key", "provider": prov}

    try:
        from src.services.camera_service import get_camera_service
        cam = get_camera_service()
        out["camera"] = {"state": "active" if cam.is_running else ("unavailable" if cam.last_error else "off"),
                         "error": cam.last_error}
    except Exception as err:  # e.g. cv2 missing
        out["camera"] = {"state": "unavailable", "error": type(err).__name__}

    try:
        from src.services import gmail_service
        st = gmail_service.status()
        out["gmail"] = {"state": "needs_reauth" if st.get("needs_reauth") else
                        "authorized" if st["authorized"] else "not_authorized"}
    except Exception as err:
        out["gmail"] = {"state": "unavailable", "error": type(err).__name__}

    if not (get_config_value("TELEGRAM_BOT_TOKEN") and get_config_value("TELEGRAM_CHAT_ID")):
        out["telegram"] = {"state": "not_configured"}
    else:
        from src.services import telegram_service
        out["telegram"] = {"state": telegram_service.polling_state()}
    return out
