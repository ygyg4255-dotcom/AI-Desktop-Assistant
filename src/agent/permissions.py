"""Permission Gate for Human-in-the-Loop safety."""
import os
import re
from pathlib import Path
from enum import Enum

from src.config.log import SECRET_ENV_NAME, get_logger
from src.config.paths import get_runtime_dir, is_network_path

logger = get_logger(__name__)


class PermissionLevel(Enum):
    """Permission levels for tools."""
    ASK = "ask"           # Always ask user
    ALLOW = "allow"       # Auto-allow for this session
    DENY = "deny"         # Auto-deny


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
        "workspace_routine",  # only structured open_app/open_folder/open_url steps, re-checked per step
        "set_battery_alert",  # only schedules a notification to the owner
        "list_battery_alerts",
        "cancel_battery_alert",
        "list_rules",  # watch rules: starting one is gated (create_rule), stopping one never needs to be
        "toggle_rule",
        "delete_rule",
        "browser_open",
        # Closing apps/windows: the owner asked for no approval/PIN (handlers verify the result).
        "app_close",
        "window_close",
        "window_control",
        "workspace_status",  # a read, like screen_find
        "switch_desktop",  # takes a number only, and going back is the same call
        "create_desktop",  # takes nothing and touches no window; not taint-exempt, because twice is not the same as once
        "move_window_to_desktop",  # reversible; not taint-exempt, because the model chooses the window by its title
        "web_fetch",  # SSRF rules are enforced unconditionally inside the handler
        "system_control",
        "youtube_play",
        # The user's explicit request is the authorization for basic UI interaction and
        # for looking through the webcam; the handlers still validate their input.
        "gui_click",
        "gui_scroll",
        "capture_camera",
        "camera_send_to_telegram",  # photo goes only to the owner's own configured chat, in memory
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
        "research",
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
        "steam_library",
        "steam_launch_game",
        "steam_search_store",
        "steam_open_store_page",
        "steam_add_to_cart",
        # Puts a Recycle Bin item back where it was; never deletes or overwrites.
        "file_restore",
        # Read-only Gmail; message bodies are wrapped as untrusted content by gmail_service.
        "gmail_list_messages",
        "gmail_read_message",
        # Reversible inbox changes; deliberately NOT taint-exempt (executor.TAINT_EXEMPT_TOOLS).
        "gmail_archive",
        "gmail_mark_read",
        "gmail_star",
        # Read-only Brave (CDP); page text is wrapped as untrusted content.
        "browser_list_tabs",
        "browser_read_page",
        # Brave tab control: the owner asked for no approval on any browser tool.
        "browser_open_url",
        "browser_switch_tab",
        "browser_close_tab",
        "browser_video_control",
        # Window/icon placement, screen and clipboard access, WhatsApp reading. The untrusted-content
        # gate still asks for these (except exempt reads) after email/web text was read in the turn.
        "desktop_icon_position",
        "move_application_window",
        "youtube_play_and_summarize",
        "capture_and_inspect_screen",
        "screen_find",
        "whatsapp_read",
        # Manual model switch, on-demand archive search, habit log: local, reversible, no side effects.
        "set_active_model", "update_user_profile",
        "search_conversation_archive",
        "log_habit",
        "get_user_habits",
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
        "claude_code_run",  # edits files autonomously: only Desktop project folders outside Ultron auto-run
        "telegram_send_file",  # sensitive paths (secrets, Wi-Fi vault, browser data) ask
        "remember",  # secret-looking text asks (memory_store.looks_secret)
        "schedule_task",  # kind=action that needs approval (shutdown, DANGEROUS tools) asks at scheduling time
        "recipe",  # save always asks; a run only returns the steps, and each one is gated when the model calls it
        "create_rule",  # asks when any action would (rule_action_gate), always for shutdown/restart/sleep
        "start_watch",  # only notifies; watching a sensitive file asks
        "lockdown_mode",  # only disarm asks (needs_approval_lockdown); arm/status run
        "phone_control",  # only status/battery/connect/media run (needs_approval_phone); transfers and power ask
        "close_desktop",  # asks when windows are open on it; an empty desktop is closed directly
        "power_control",  # shutdown/restart ask (needs_approval_power_control); lock/sleep/cancel run
        # PIN policy: only power, file move/delete and uninstall always ask. These run directly
        # unless the call is destructive (overwrite, sensitive/launchable target, or a terminal
        # command that shuts down, moves/deletes files or uninstalls software).
        "terminal_execute",  # needs_approval_terminal_command
        "file_write",        # needs_approval_file_write: overwriting asks, creating does not
        "file_copy",         # needs_approval_file_copy: overwriting asks
        "create_and_send_pdf",  # asks only when the target .pdf already exists
        "gui_type",          # Enter into a shell/Run dialog or a command-looking line asks; handlers refuse secrets
        "gui_hotkey",        # Win+R / Win+X ask; Enter / Ctrl+V into a shell ask
        "clipboard_manager",  # paste into a focused shell asks (A-4); every other action runs
    }

    # Tools that require explicit permission
    DANGEROUS_TOOLS = {
        "file_delete",
        "file_move",
        "code_edit",
        # Gmail send: every call is approved individually (+PIN).
        "gmail_send_email",
        "gmail_trash",  # moves mail to Trash; every call asks (+PIN)
        # Sends a message to a third party; every call is approved.
        "whatsapp_send",
    }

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
        """True if a session/remembered "allow always" must never apply to this tool.

        Only SAFE tools may be blanket-allowed: DANGEROUS ones always ask (PIN policy), and the
        taint gate skips them on that assumption, so an "allow" row would bypass both."""
        return not self.is_safe(tool_name)

    def set_session_permission(self, tool_name: str, level: PermissionLevel) -> None:
        """Set permission level for the current session."""
        if level == PermissionLevel.ALLOW and self.refuses_blanket_allow(tool_name):
            return  # a blanket allow would defeat the per-call checks
        self._session_rules[tool_name] = level

    def clear_session_permissions(self) -> None:
        """Clear all session permissions."""
        self._session_rules.clear()


# === Per-call input checks used by conditional tools ===

_SENSITIVE_SUFFIXES = (".pem", ".key", ".pfx", ".p12", ".ppk", ".kdbx", ".ovpn")
_SENSITIVE_PREFIXES = ("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "client_secret",
                       "wifi_vault", ".wifi_vault")  # Wi-Fi vault, its .corrupt-* and temp copies
_SENSITIVE_NAMES = {"memory.json", "status.json", ".git-credentials", ".npmrc", ".pypirc", ".netrc", "_netrc",
                    "credentials.json", "consolehost_history.txt", ".gitconfig", "token.json"}
_SENSITIVE_DIRS = {".ssh", ".aws", ".gnupg", "user data",  # "User Data": Chrome/Edge/Brave profiles
                   ".kube", ".docker", ".azure", ".claude", ".ai-desktop-assistant"}
_SENSITIVE_DIR_PAIRS = {
    ("mozilla", "firefox"),
    ("firefox", "profiles"),
    ("microsoft", "credentials"),
    ("microsoft", "protect"),
    ("microsoft", "vault"),
    ("system32", "config"),
    (".config", "gh"),
    (".config", "gcloud"),
}


def _canonical_candidates(path: str) -> set:
    """Resolved forms of ``path`` (symlinks and ".." resolved, case-folded)."""
    raw = os.path.expanduser(str(path).strip().strip('"'))
    return {os.path.realpath(raw).lower(), os.path.realpath(os.path.expandvars(raw)).lower()}


def is_sensitive_path(path: str) -> bool:
    """True if ``path`` resolves to a credential/secret/browser-data location."""
    if not str(path).strip():
        return False
    if is_network_path(path):
        return True  # fail closed without realpath(): touching a UNC path leaks NTLM credentials
    runtime = os.path.realpath(get_runtime_dir()).lower()
    for resolved in _canonical_candidates(path):
        if resolved == runtime or resolved.startswith(runtime.rstrip("\\/") + os.sep):
            return True  # Ultron's own state: Gmail OAuth files, history, logs, DBs, Wi-Fi vault

        parts = list(Path(resolved).parts)
        # Drop NTFS alternate-data-stream suffixes and trailing dots/spaces Windows ignores.
        parts = [parts[0]] + [p.split(":")[0].rstrip(". ") for p in parts[1:]]
        if len(parts) < 2:
            continue
        name = parts[-1]
        if name in ("login data", "login data for account", "web data") and any(
                p in ("opera", "opera software", "vivaldi", "opera stable") for p in parts[1:-1]):
            return True  # Opera/Vivaldi keep credentials in Roaming without a "User Data" folder
        if (name == ".env" or name.startswith(".env.") or name.endswith(".env")
                or name.endswith(_SENSITIVE_SUFFIXES)
                or name.startswith(_SENSITIVE_PREFIXES)
                or name in _SENSITIVE_NAMES):
            return True
        if any(p in _SENSITIVE_DIRS or p.endswith("-brave-profile") for p in parts[1:]):
            return True
        if any(pair in _SENSITIVE_DIR_PAIRS for pair in zip(parts[1:], parts[2:])):
            return True
    return False


# Files that run or load later (L-2): also opened by file_open (N-19: RISKY_OPEN_EXTENSIONS is a superset).
_WRITE_TRIGGER_EXTENSIONS = {".pth", ".dll", ".rdp", ".theme", ".library-ms", ".docm", ".xll", ".sct", ".html", ".htm",
                             ".svg", ".chm", ".wsc", ".xlam", ".pptm", ".application", ".settingcontent-ms"}
RISKY_OPEN_EXTENSIONS = {
    ".exe", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".msi", ".lnk",
    # same class of launchable/scriptable targets
    ".com", ".scr", ".pif", ".vbe", ".jse", ".wsf", ".wsh", ".hta", ".reg",
    ".msc", ".cpl", ".jar", ".msp", ".psm1", ".url", ".appref-ms", ".py", ".pyw",
}
RISKY_OPEN_EXTENSIONS |= _WRITE_TRIGGER_EXTENSIONS | {
    ".scf", ".search-ms", ".appinstaller", ".appx", ".msix", ".msixbundle", ".iso", ".vhd",
    ".vhdx", ".diagcab", ".xlsm", ".dotm", ".potm", ".ppam",
}


def _has_risky_extension(path: str) -> bool:
    for candidate in {str(path).strip().strip('"'), *_canonical_candidates(path)}:
        name = Path(candidate).name.split(":")[0].rstrip(". ").lower()  # strip ADS / trailing dots
        if os.path.splitext(name)[1] in RISKY_OPEN_EXTENSIONS:
            return True
    return False


def needs_approval_file_read(path: str) -> bool:
    return is_sensitive_path(path)


def needs_approval_telegram_send_file(path: str) -> bool:
    return is_sensitive_path(path)


def needs_approval_claude_code(project_path: str = "") -> bool:
    """Auto-run only inside a Desktop project folder that is not Ultron's own code."""
    from src.config.paths import get_desktop_dir
    from src.services.claude_code_service import resolve_project_path
    try:
        target = Path(os.path.realpath(resolve_project_path(project_path or None)))
        desktop = Path(os.path.realpath(get_desktop_dir()))
        ultron = Path(os.path.realpath(Path(__file__).resolve().parents[2]))
        if is_sensitive_path(str(target)):
            return True
        inside = lambda base: target == base or base in target.parents
        return inside(ultron) or not inside(desktop) or target == desktop
    except (OSError, ValueError):
        return True


def needs_approval_file_open(path: str) -> bool:
    """Documents auto-open; launchable/scriptable file types need approval."""
    return _has_risky_extension(path)


def needs_approval_power_control(action: str) -> bool:
    """Shutdown and restart always need approval (PIN when set); lock, sleep and cancel do not."""
    return str(action or "").strip().lower() in ("shutdown", "restart")


def needs_approval_lockdown(action: str) -> bool:
    """Disarming drops the guard, so it asks (voice and injected text can never approve); arm/status run."""
    return str(action or "").strip().lower() not in ("arm", "status")


def needs_approval_phone(action: str) -> bool:
    """Phone file transfers, reboot and power-off ask (PIN when set); read-only/media actions run. Unknown asks."""
    return str(action or "").strip().lower() not in ("status", "battery", "connect", "media")


def needs_approval_file_write(path: str, exists: bool) -> bool:
    """Creating a plain new file runs; overwriting, sensitive paths and launchable types ask."""
    return exists or is_sensitive_path(path) or _has_risky_extension(path) or _is_write_trigger_path(path)


_WRITE_TRIGGER_DIR_PAIRS = {(".git", "hooks")}
_STARTUP_PARTS = {"startup", "start menu"}


def _is_write_trigger_path(path: str) -> bool:
    for cand in {str(path).strip().strip('"').lower(), *_canonical_candidates(path)}:
        parts = [p.split(":")[0].rstrip(". ") for p in Path(cand).parts]
        if os.path.splitext(parts[-1] if parts else "")[1] in _WRITE_TRIGGER_EXTENSIONS:
            return True
        if "site-packages" in parts or _STARTUP_PARTS & set(parts[:-1]):
            return True
        if any(pair in _WRITE_TRIGGER_DIR_PAIRS for pair in zip(parts, parts[1:])):
            return True
    return False


def needs_approval_file_copy(src: str, dst: str, dst_exists: bool) -> bool:
    return (dst_exists or is_sensitive_path(src) or is_sensitive_path(dst) or _has_risky_extension(dst)
            or _is_write_trigger_path(dst) or _is_write_trigger_path(src))


# The three PIN categories, as seen in a shell command line. Matched over the whole string so
# wrappers (powershell -c "...", cmd /c ...) are covered too.
# shortcut: a denylist cannot see through every obfuscation; encoded/dynamic commands ask
# outright, and the untrusted-content gate still covers prompt injection. Upgrade: parse the AST.
_TERMINAL_ASK = re.compile(
    r"\b(?:shutdown(?:\.exe)?|restart-computer|stop-computer|reboot|poweroff|win32shutdown"  # power
    r"|rm|rmdir|rd|del|erase|ri|remove-item|unlink|delete|rmtree"                            # delete
    r"|mv|move|mi|move-item|ren|rename|rni|rename-item|movefile|moveto"                      # move
    r"|uninstall|uninstall-\w+|remove-appxpackage|remove-appxprovisionedpackage"              # uninstall
    r"|format-volume|clear-disk|remove-partition|diskpart|robocopy\b[^\n]*/(?:mir|purge|mov)"  # mass delete / move
    r"|os\.(?:remove|rename|replace|unlink|rmdir)|clear-content|set-content|add-content|out-file"  # overwrite
    r"|copy-item\b[^\n]*-force|reg(?:\.exe)?(?=\s)|schtasks|mklink|set-mppreference|netsh|taskkill|start-process"
    r"|env(?=:)|getenvironmentvariables?|mshta|wmic|certutil|bitsadmin|rundll32|wsl|cipher|takeown"      # R-1: other move/exec/admin
    r"|stop-service|stop-process|set-itemproperty|\.delete\("
    # R-1: write-and-run scripts, persistence, installs, process command lines (HUD token in argv)
    r"|new-item|tee-object|export-\w+|new-itemproperty|invoke-item|add-type|new-service|compress-archive|regsvr32"
    r"|cscript|wscript|win32_process|commandline"
    r"|adb"  # N-20: phone pulls, call intents and input injection go through approval like phone_control
    r"|git\s+(?:clean|reset|checkout\s+--)|(?:pip[\d.]*|npm|npx|yarn|pnpm)\s+(?:install|i|add)"
    r"|(?:enc|encodedcommand|iex|invoke-expression|frombase64string"                          # unclassifiable
    r"|invoke-command|icm|scriptblock|encodedarguments))\b"
    r"|\[[\w.]*diagnostics\.process\]|\[[\w.]*io\.(?:file|directory)\]|-w(?:indowstyle)?\s+hidden|-nop(?:rofile)?(?=\s|$)"
    r"|\b(?:curl|iwr|invoke-webrequest|irm|invoke-restmethod|wget)\b[^\n]*(?:127\.\d+\.\d+\.\d+|localhost|\[::1\])"
    # powershell -e/-ec/-enc... (prefixes of -EncodedCommand; not -Encoding, not robocopy /E)
    r"|\b(?:powershell|pwsh)\b[^\n]*\s[-/]e(?:c|n(?:c(?:o(?:d(?:e(?:d(?:c\w*)?)?)?)?)?)?)?(?=\s|$)"
    r"|\bformat\s+[a-z]:"
    r"|(?:^|[;&|(\n]|\s[-/](?:c|k|command)\s)\s*set(?![-\w.])"  # N-31: bare `set` dumps the environment
    # short words only as the command itself (line/pipe start or after cmd /c, powershell -c), never inside args/paths
    r"|(?:^|[;&|(\n]|\s[-/](?:c|k|command)\s)\s*(?:copy|xcopy|cpi|ni|cp|sp|kill|spps|ii|saps|start|tee|ssh|scp"
    r"|ac|clc|sc(?=\s+(?!(?:query|queryex|qc|qdescription|enumdepend)\b)\S)|net\s+(?:user|localgroup|group|share|stop|start|use|accounts))\b"
    r"|\b(?:python[\d.]*|py|pythonw|node)(?:\.exe)?\s+-[ce]\b|\s-file\b|\bcmd(?:\.exe)?\b[^\n]*/[ck]\s+start\b"
    r"|\b(?:cmd(?:\.exe)?\s+/[ck]|pwsh|powershell)\b[^\n]*\.(?:bat|cmd|ps1|vbs)\b|\s-f\s"  # A-2: run a script
    r"|\b(?:pythonw?|py|node)(?:\.exe)?\s+[^-\s]"
    r"|\b(?:iwr|invoke-webrequest|curl|wget)\b[^\n]*-outfile\b"
    r"|(?:^|[;&|(\n])\s*[\w:\\/.~-]*[\w-]\.(?:bat|cmd|ps1|vbs|exe|msi|scr|lnk)\b"  # R-1: running a script/binary
    r"|>|[&.]\s*[\"']?\$"  # redirection writes/overwrites; variable-assembled calls (& $x, . $x)
    r"|(?:^|[;|(\s])[&.]\s*\("  # A-1: computed call names, &($a+$b)
    r"|\bmsiexec\b[^\n]*\s/(?:x|uninstall)\b|\b(?:apt|apt-get|dnf|yum|brew)\s+(?:remove|purge)\b"
    r"|::(?:delete|move)\w*|\.(?:delete|move)\w*\(|\$executioncontext|\b(?:gcm|get-command)\b"
    r"|\bsystemctl\s+(?:reboot|poweroff|halt)\b|\binit\s+[06]\b",
    re.IGNORECASE,
)
# N-31: reads a secret variable by name (%X%, !X!, $env:X, sh $X) or dumps the environment. Also names the risk on approval cards.
SECRET_ENV_READ = (
    rf"[%!]{SECRET_ENV_NAME}(?=[%!:])|\benv:{SECRET_ENV_NAME}|(?-i:\$\{{?{SECRET_ENV_NAME})"
    r"|(?:^|[;&|({\n]|\s[-/](?:\w*c|k|command)(?=\W|set\b)|\b(?:do|else)\b|\bif\b[^\n]{0,200}\s)[\s@(]*(?:set(?:\s+\w+)?|env(?:\.exe)?)\s*(?=$|[&|;)}>\n])"
    r"|\bprintenv\b|\bgetenvironmentvariables?\b|\.environment(?:variables)?\b(?!\])|\benvironment::"
    r"|(?:\bhkcu:?|\bhkey_current_user|\bsession manager)[\\/]+environment\b"
)
_SECRET_ENV_READ_RE = re.compile(SECRET_ENV_READ, re.IGNORECASE)
# cmd ^-escapes, PowerShell backtick escapes and 'Rem'+'ove-Item' concatenation hide words from the regex.
_QUOTE_CONCAT = re.compile(r"""['"]\s*\+\s*['"]""")


_ARG_SPLIT = re.compile(r"""[\s"'`|;&,<>()=]+""")
_ARG_PREFIX = re.compile(r"^(?:-\w+:|[\w.\\]+::)")  # -Path:<unc>, FileSystem::<unc>
_HOME_ANCHOR = re.compile(r"^(?:~|%|\$)")
_DYNAMIC = re.compile(r"[*?\[$]")
_QUOTED = re.compile(r'"([^"]+)"|\'([^\']+)\'')  # R-2: quoted paths with spaces survive intact


def _risky_terminal_arg(token: str) -> bool:
    """R-4: sensitive file, UNC path (also behind -Param: / Provider:: prefixes), or a home-anchored
    wildcard/variable path that could resolve to a secret at run time."""
    t = _ARG_PREFIX.sub("", token)
    if len(t) <= 2:
        return False
    return (is_sensitive_path(t) or is_network_path(t) or _is_write_trigger_path(t)
            or bool(_HOME_ANCHOR.match(t) and _DYNAMIC.search(t) and re.search(r"[\\/]", t)))


def needs_approval_terminal_command(command: str) -> bool:
    """True if the command shuts down/restarts, moves/deletes files, uninstalls software, reads secret variables,
    or can't be classified."""
    text = str(command or "")
    folded = _QUOTE_CONCAT.sub("", text).translate({ord(c): None for c in "^`'\""})
    return (not text.strip() or any(rx.search(t) for rx in (_TERMINAL_ASK, _SECRET_ENV_READ_RE) for t in (text, folded))
            or any(_risky_terminal_arg(t) for t in _ARG_SPLIT.split(text) + _ARG_SPLIT.split(folded))
            or any(_risky_terminal_arg(q.strip()) for m in _QUOTED.findall(text) for q in m if q))


_PLAIN_APP_NAME = re.compile(r"^\w[\w .+\-()]{0,63}$")
_SETTINGS_URI = re.compile(r"^ms-settings:[\w\-./]*$", re.IGNORECASE)


# Shells, interpreters and admin consoles: launching one is a free command line.
_SHELL_APPS = frozenset({"powershell", "pwsh", "cmd", "wt", "mshta", "wscript", "cscript", "regedit", "mmc",
                         "rundll32", "python", "pythonw", "terminal", "windowsterminal", "command", "prompt", "bash",
                         "wsl", "py", "pyw", "powershell_ise", "conhost", "node", "ssh", "msiexec",
                         # R-3: other terminals and distro launchers
                         "gitbash", "openconsole", "ubuntu", "debian", "kali", "alacritty", "mintty", "wezterm"})


def _shell_tokens(name: str) -> set:
    """R-3: split on space, dot, hyphen and underscore (git-bash, pwsh-preview) and also keep each
    token with trailing version digits dropped (powershell7, ubuntu2204, python3)."""
    parts = [p for p in re.split(r"[\s.\-_]+", name.lower()) if p]
    whole = re.sub(r"[\s.\-_]+", "", name.lower())
    return {t for p in parts + [whole] for t in (p, re.sub(r"\d+$", "", p))}


def needs_approval_app_open(app_name: str = "", path: str = "") -> bool:
    """Only a plain app name (no path, extension, shell/interpreter or metacharacters) auto-opens."""
    if str(path or "").strip():
        return True
    name = str(app_name or "").strip()
    if _SETTINGS_URI.match(name):
        return False
    if not _PLAIN_APP_NAME.match(name):
        return True  # separators, drive letters, quotes, &|<>^% etc.
    if _SHELL_APPS & _shell_tokens(name):
        return True  # "powershell -enc ...", "cmd.exe", "python"
    return _has_risky_extension(name)


_WIN_KEYS = {"win", "windows", "winleft", "winright", "cmd", "command"}
_SHELL_WINDOW = re.compile(r"^run$|powershell|pwsh|command prompt|\bcmd\b|windows terminal|\bwsl\b|\bbash\b"
                           r"|\bmingw(?:32|64)\b|\bmsys\b|\bgit bash\b|\bubuntu\b|\balacritty\b|\bmintty\b", re.I)


# R-4: terminal emulators, consoles and distro launchers whose window takes a typed command line.
_SHELL_PROCS = {"windowsterminal", "wt", "conhost", "cmd", "powershell", "pwsh", "wsl", "bash", "openconsole",
                "powershell_ise", "ubuntu", "debian", "kali", "alacritty", "mintty", "git-bash", "wezterm-gui",
                "wezterm", "sh", "zsh", "code"}  # "code": VS Code's integrated terminal


def _proc_is_shell(proc: str) -> bool:
    """Foreground process stem is a shell; version suffixes (ubuntu2204, pwsh7) count too."""
    return bool(proc) and (proc in _SHELL_PROCS or re.sub(r"[\d.]+$", "", proc) in _SHELL_PROCS)


def _foreground_process_stem() -> str:
    try:
        import psutil
        import win32gui
        import win32process
        pid = win32process.GetWindowThreadProcessId(win32gui.GetForegroundWindow())[1]
        return re.sub(r"\.exe$", "", psutil.Process(pid).name().lower())
    except Exception as e:  # no GUI / lookup failed: the title and command checks still apply
        logger.debug("foreground process lookup failed: %s", e)
        return ""


def foreground_is_password_prompt() -> bool:
    """A Windows sign-in, credential or administrator (UAC) prompt has the focus. By process, so in every display language."""
    return _foreground_process_stem() in {"credentialuibroker", "consent", "logonui"}


def foreground_is_shell(window_title: str = "", process_name: str = None) -> bool:
    """A-4: the focused window is a shell or Run dialog, so Enter / paste submits a command line."""
    proc = _foreground_process_stem() if process_name is None else re.sub(r"\.exe$", "", str(process_name).lower())
    return bool(_SHELL_WINDOW.search(window_title or "")) or _proc_is_shell(proc)


def needs_approval_gui_hotkey(keys, window_title: str = "", process_name: str = None) -> bool:
    """Win+R (Run) and Win+X (admin menu) are a command line in two keystrokes; Ctrl+Win+F4 closes a virtual desktop
    without the question close_desktop asks; Enter or Ctrl+V into a shell submits what an earlier gui_type left there."""
    ks = {str(k).strip().lower() for k in keys or []}
    if ks & _WIN_KEYS and ks & {"r", "x", "f4"}:
        return True
    submits = bool(ks & {"enter", "return"}) or {"ctrl", "v"} <= ks
    return submits and foreground_is_shell(window_title, process_name)


def needs_approval_gui_type(text: str, press_enter: bool, window_title: str = "", process_name: str = None) -> bool:
    """Typing + Enter into a shell / Run dialog, or a command-looking line, executes it."""
    if not (press_enter or "\n" in text or "\r" in text):
        return False
    proc = _foreground_process_stem() if process_name is None else re.sub(r"\.exe$", "", str(process_name).lower())
    return (bool(_SHELL_WINDOW.search(window_title or "")) or _proc_is_shell(proc)
            or needs_approval_terminal_command(text))


# Processes app_close / window_close must never touch (hard refusal, not an approval prompt).
_PROTECTED_PROC = re.compile(r"^(?:csrss|winlogon|lsass|explorer|ultron|piper|pythonw?[\d.]*|py)$")


_DETACHED_BROWSERS = {"chrome", "msedge", "brave", "firefox"}


def _own_tree_pids() -> set:
    import psutil
    try:
        me = psutil.Process(os.getpid())
        # Children are not listed: user apps Ultron launched are closable; its own helpers
        # (python/pythonw/py/piper/ultron) are refused by name in _PROTECTED_PROC.
        return {me.pid} | {p.pid for p in me.parents()}
    except psutil.Error:
        return {os.getpid()}


def protected_process_reason(name: str = "", pid=None, allow_explorer: bool = False) -> str:
    """Non-empty refusal text if the process is system-critical or part of Ultron's own tree."""
    stem = re.sub(r"\.exe$", "", str(name or "").strip().lower())
    if _PROTECTED_PROC.match(stem) and not (allow_explorer and stem == "explorer"):
        return f"'{stem}' is a protected process and cannot be closed."
    # Detached user apps may sit in Ultron's tree (explorer is an ancestor; the HUD browser is detached).
    if stem in _DETACHED_BROWSERS or (allow_explorer and stem == "explorer"):
        return ""
    if pid is not None and int(pid) in _own_tree_pids():
        return "That process belongs to Ultron itself and cannot be closed."
    return ""
