"""Permission Gate for Human-in-the-Loop safety."""
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from enum import Enum


class PermissionLevel(Enum):
    """Permission levels for tools."""
    ASK = "ask"           # Always ask user
    ALLOW = "allow"       # Auto-allow for this session
    DENY = "deny"         # Auto-deny


@dataclass
class PermissionRule:
    """Rule for tool permission."""
    tool_name: str
    level: PermissionLevel
    conditions: Optional[dict] = None


class PermissionGate:
    """Manages permission decisions for tool execution."""

    # Tools that are always safe (no permission needed)
    SAFE_TOOLS = {
        "file_search",
        "file_list",
        "process_list",
        "usage_summary",
        "load_tool_pack",
        "system_info",
        "browser_open",
        # Closing apps/windows: the owner asked for no approval/PIN (handlers verify the result).
        "app_close",
        "window_close",
        "window_control",
        "web_fetch",  # SSRF rules are enforced unconditionally inside the handler
        "system_control",
        "youtube_play",
        "create_and_send_pdf",
        # The user's explicit request is the authorization for basic UI interaction and
        # for looking through the webcam; the handlers still validate their input.
        "gui_click",
        "gui_scroll",
        "capture_camera",
        "camera_start",  # turning the camera on/off is the user's explicit request;
        "camera_stop",   # frames stay in RAM and never go to Claude unless asked
        # Reminders only schedule text to be spoken / logged / sent to the owner's own chat.
        "set_reminder",
        "list_reminders",
        "list_scheduled_tasks",
        "cancel_scheduled_task",
        "cancel_reminder",
        # Daily-driver tools: the owner asked for no approval on these (approval stays on
        # file delete/move). Handlers validate inputs and run fixed argv commands only.
        "media_control",
        "play_music",
        "network_control",
        "todo_add",
        "todo_list",
        "todo_complete",
        "todo_delete",
        "note_save",
        "note_list",
        "note_read",
        "open_url",
        "web_search",
        # Artcraft apps (DeckCraft, WordCraft, GridCraft, PdfCraft): the owner asked for no
        # approval on these. Writes are staged and verified before replacing a file.
        "deckcraft_create",
        "deckcraft_read",
        "deckcraft_edit",
        "wordcraft_create",
        "wordcraft_read",
        "wordcraft_edit",
        "gridcraft_create",
        "gridcraft_read",
        "gridcraft_edit",
        "pdfcraft_read",
        "pdfcraft_merge",
        "pdfcraft_split",
        # Steam: read-only library scan, public store search, and steam:// URIs built only
        # from a validated numeric appid (never free text).
        "steam_list_installed",
        "steam_launch_game",
        "steam_search_store",
        "steam_open_store_page",
        "steam_add_to_cart",
        # Puts a Recycle Bin item back where it was; never deletes or overwrites.
        "file_restore",
        # Read-only Gmail; message bodies are wrapped as untrusted content by gmail_service.
        "gmail_list_messages",
        "gmail_read_message",
        # Read-only Brave (CDP); page text is wrapped as untrusted content.
        "browser_list_tabs",
        "browser_read_page",
        # Brave tab control: the owner asked for no approval on any browser tool.
        "browser_open_url",
        "browser_switch_tab",
        "browser_close_tab",
        "browser_video_control",
    }

    # Tools that auto-run only for low-risk inputs; the handler decides per call
    # (see is_sensitive_path / needs_approval_* below) and asks otherwise.
    # They must NOT be in SAFE_TOOLS, which would pass approved=True unconditionally,
    # and a blanket "allow" (session or remembered) is refused for them.
    CONDITIONAL_TOOLS = {
        "file_read",
        "file_open",
        "app_open",
        "send_to_telegram",
        "telegram_send_file",  # sensitive paths (secrets, Wi-Fi vault, browser data) ask
        "claude_code_run",  # edits files autonomously: only Desktop project folders outside Altron auto-run
        "remember",  # secret-looking text asks (memory_store.looks_secret)
        "schedule_task",  # kind=action that needs approval (shutdown, DANGEROUS tools) asks at scheduling time
        "power_control",  # shutdown/restart ask (needs_approval_power_control); lock/sleep/cancel run
    }

    # Tools that require explicit permission
    DANGEROUS_TOOLS = {
        "file_write",
        "file_delete",
        "file_move",
        "file_copy",
        "terminal_execute",
        "code_edit",
        # GUI automation that types: every call is approved individually (see GUI_TOOLS)
        "gui_type",
        "gui_hotkey",
        # Gmail send: every call is approved individually (+PIN).
        "gmail_send_email",
    }

    # Keyboard automation. Always DANGEROUS, and a blanket "allow" (session or
    # remembered) is refused so each keystroke batch needs its own approval.
    # (gui_click / gui_scroll are SAFE: see SAFE_TOOLS.)
    GUI_TOOLS = {"gui_type", "gui_hotkey", "gmail_send_email"}

    def __init__(self):
        self._session_rules: dict[str, PermissionLevel] = {}

    def is_safe(self, tool_name: str) -> bool:
        """Check if a tool is considered safe."""
        return tool_name in self.SAFE_TOOLS

    def is_dangerous(self, tool_name: str) -> bool:
        """Check if a tool is considered dangerous."""
        return tool_name in self.DANGEROUS_TOOLS

    def requires_permission(self, tool_name: str) -> bool:
        """Check if a tool requires user permission."""
        return tool_name in self.DANGEROUS_TOOLS

    def get_permission_level(self, tool_name: str) -> PermissionLevel:
        """Get the current permission level for a tool."""
        # Check session rules first
        if tool_name in self._session_rules:
            return self._session_rules[tool_name]

        # Default based on tool type
        if self.is_safe(tool_name):
            return PermissionLevel.ALLOW
        return PermissionLevel.ASK

    def is_conditional(self, tool_name: str) -> bool:
        """True if the handler decides per call whether approval is needed."""
        return tool_name in self.CONDITIONAL_TOOLS

    def refuses_blanket_allow(self, tool_name: str) -> bool:
        """True if a session/remembered "allow always" must never apply to this tool."""
        return self.is_conditional(tool_name) or tool_name in self.GUI_TOOLS

    def set_session_permission(self, tool_name: str, level: PermissionLevel) -> None:
        """Set permission level for the current session."""
        if level == PermissionLevel.ALLOW and self.refuses_blanket_allow(tool_name):
            return  # a blanket allow would defeat the per-call checks
        self._session_rules[tool_name] = level

    def clear_session_permissions(self) -> None:
        """Clear all session permissions."""
        self._session_rules.clear()

    def get_permission_message(self, tool_name: str, tool_input: dict) -> str:
        """Generate a human-readable permission message."""
        messages = {
            "file_write": f"Write to file: {tool_input.get('path', 'unknown')}",
            "file_delete": f"Delete file: {tool_input.get('path', 'unknown')}",
            "file_copy": f"Copy: {tool_input.get('source', 'unknown')} -> {tool_input.get('destination', 'unknown')}",
            "file_move": f"Move/rename: {tool_input.get('source', 'unknown')} -> {tool_input.get('destination', 'unknown')}",
            "terminal_execute": f"Run command: {tool_input.get('command', 'unknown')[:100]}",
            "app_close": f"Close application: {tool_input.get('app_name', 'unknown')}",
            "window_close": f"Close window: {tool_input.get('title') or tool_input.get('hwnd', 'unknown')}",
            "browser_open_url": f"Open in browser: {str(tool_input.get('url', 'unknown'))[:200]}",
            "browser_switch_tab": f"Switch browser tab: {tool_input.get('query', 'unknown')}",
            "browser_close_tab": f"Close browser tab: {tool_input.get('query', 'unknown')}",
            "code_edit": f"Edit file: {tool_input.get('path', 'unknown')} (targeted replace)",
            "gui_type": f"Type text: {str(tool_input.get('text', ''))[:60]!r}",
            "gui_hotkey": f"Press hotkey: {tool_input.get('keys', 'unknown')}",
        }
        return messages.get(tool_name, f"Execute tool: {tool_name}")


# === Per-call input checks used by conditional tools ===

_SENSITIVE_SUFFIXES = (".pem", ".key", ".pfx", ".p12", ".ppk", ".kdbx")
_SENSITIVE_PREFIXES = ("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
                       "wifi_vault", ".wifi_vault")  # Wi-Fi vault, its .corrupt-* and temp copies
_SENSITIVE_NAMES = {"memory.json", "status.json"}
_SENSITIVE_DIRS = {".ssh", ".aws", ".gnupg", "user data"}  # "User Data": Chrome/Edge/Brave profiles
_SENSITIVE_DIR_PAIRS = {
    ("mozilla", "firefox"),
    ("firefox", "profiles"),
    ("microsoft", "credentials"),
    ("microsoft", "protect"),
    ("microsoft", "vault"),
    ("system32", "config"),
}


def _canonical_candidates(path: str) -> set:
    """Resolved forms of ``path`` (symlinks and ".." resolved, case-folded)."""
    raw = os.path.expanduser(str(path).strip().strip('"'))
    return {os.path.realpath(raw).lower(), os.path.realpath(os.path.expandvars(raw)).lower()}


def is_sensitive_path(path: str) -> bool:
    """True if ``path`` resolves to a credential/secret/browser-data location."""
    if not str(path).strip():
        return False
    for resolved in _canonical_candidates(path):
        parts = list(Path(resolved).parts)
        # Drop NTFS alternate-data-stream suffixes and trailing dots/spaces Windows ignores.
        parts = [parts[0]] + [p.split(":")[0].rstrip(". ") for p in parts[1:]]
        if len(parts) < 2:
            continue
        name = parts[-1]
        if (name == ".env" or name.startswith(".env.") or name.endswith(".env")
                or name.endswith(_SENSITIVE_SUFFIXES)
                or name.startswith(_SENSITIVE_PREFIXES)
                or name in _SENSITIVE_NAMES):
            return True
        if any(p in _SENSITIVE_DIRS for p in parts[1:]):
            return True
        if any(pair in _SENSITIVE_DIR_PAIRS for pair in zip(parts[1:], parts[2:])):
            return True
    return False


RISKY_OPEN_EXTENSIONS = {
    ".exe", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".msi", ".lnk",
    # same class of launchable/scriptable targets
    ".com", ".scr", ".pif", ".vbe", ".jse", ".wsf", ".wsh", ".hta", ".reg",
    ".msc", ".cpl", ".jar", ".msp", ".psm1", ".url", ".appref-ms", ".py", ".pyw",
}


def _has_risky_extension(path: str) -> bool:
    for candidate in {str(path).strip().strip('"'), *_canonical_candidates(path)}:
        name = Path(candidate).name.split(":")[0].rstrip(". ").lower()  # strip ADS / trailing dots
        if os.path.splitext(name)[1] in RISKY_OPEN_EXTENSIONS:
            return True
    return False


def needs_approval_file_read(path: str) -> bool:
    return is_sensitive_path(path)


def needs_approval_claude_code(project_path: str = "") -> bool:
    """Auto-run only inside a Desktop project folder that is not Altron's own code."""
    from src.config.paths import get_desktop_dir
    from src.services.claude_code_service import resolve_project_path
    try:
        target = Path(os.path.realpath(resolve_project_path(project_path or None)))
        desktop = Path(os.path.realpath(get_desktop_dir()))
        altron = Path(os.path.realpath(Path(__file__).resolve().parents[2]))
        if is_sensitive_path(str(target)):
            return True
        inside = lambda base: target == base or base in target.parents
        return inside(altron) or not inside(desktop) or target == desktop
    except (OSError, ValueError):
        return True


def needs_approval_telegram_send_file(path: str) -> bool:
    return is_sensitive_path(path)


def needs_approval_file_open(path: str) -> bool:
    """Documents auto-open; launchable/scriptable file types need approval."""
    return _has_risky_extension(path)


def needs_approval_power_control(action: str) -> bool:
    """Shutdown and restart always need approval (PIN when set); lock, sleep and cancel do not."""
    return str(action or "").strip().lower() in ("shutdown", "restart")


_PLAIN_APP_NAME = re.compile(r"^\w[\w .+\-()]{0,63}$")
_SETTINGS_URI = re.compile(r"^ms-settings:[\w\-./]*$", re.IGNORECASE)


def needs_approval_app_open(app_name: str = "", path: str = "") -> bool:
    """Only a plain app name (no path, extension, or shell metacharacters) auto-opens."""
    if str(path or "").strip():
        return True
    name = str(app_name or "").strip()
    if _SETTINGS_URI.match(name):
        return False
    if not _PLAIN_APP_NAME.match(name):
        return True  # separators, drive letters, quotes, &|<>^% etc.
    return _has_risky_extension(name)
