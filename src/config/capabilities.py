"""User permission toggles (Camera / Microphone / Files / Keyboard & Input), enforced in Tool.run.

Stored as ALTRON_ALLOW_<NAME>=true|false through the normal config path (default: allowed).
"""
from typing import Dict, Optional, Tuple

from src.config.settings import get_config_value, update_env_file

CAPABILITIES = ("camera", "microphone", "files", "keyboard")
_OFF = ("0", "false", "no", "off")

# Tools gated by a capability. Anything not listed is not covered by a toggle.
TOOL_CAPABILITY: Dict[str, Tuple[str, ...]] = {
    **dict.fromkeys(("capture_camera", "camera_send_to_telegram", "camera_start", "camera_stop"), ("camera",)),
    **dict.fromkeys(("file_search", "file_list", "file_read", "file_write", "file_delete", "file_restore",
                     "file_copy", "file_move", "file_open", "code_edit", "terminal_execute", "claude_code_run",
                     "telegram_send_file", "create_and_send_pdf", "note_save", "note_list", "note_read",
                     *(f"{k}craft_{v}" for k in ("deck", "grid", "word") for v in ("create", "edit", "read")),
                     "pdfcraft_merge", "pdfcraft_read", "pdfcraft_split"), ("files",)),
    **dict.fromkeys(("gui_click", "gui_type", "gui_hotkey", "gui_scroll", "clipboard_manager",
                     "whatsapp_send"), ("keyboard",)),
}
_LABEL = {"camera": "Camera", "microphone": "Microphone", "files": "Files", "keyboard": "Keyboard & Input"}


def is_enabled(capability: str) -> bool:
    return get_config_value(f"ALTRON_ALLOW_{capability.upper()}", default="true").lower() not in _OFF


def get_all() -> Dict[str, bool]:
    return {c: is_enabled(c) for c in CAPABILITIES}


def set_enabled(values: Dict[str, bool]) -> None:
    unknown = set(values) - set(CAPABILITIES)
    if unknown:
        raise ValueError(f"unknown permission(s): {', '.join(sorted(unknown))}")
    update_env_file({f"ALTRON_ALLOW_{c.upper()}": "true" if v else "false" for c, v in values.items()})


def refusal(tool_name: str) -> Optional[str]:
    """Clear refusal message when the tool's capability is switched off, else None."""
    cap = next((c for c in TOOL_CAPABILITY.get(tool_name, ()) if not is_enabled(c)), None)  # any group OFF refuses
    if cap:
        return (f"{_LABEL[cap]} access is turned OFF in Ultron's Settings, so {tool_name} cannot run. "
                f"Ask the user to switch {_LABEL[cap]} ON in the HUD settings if they want this.")
    return None
