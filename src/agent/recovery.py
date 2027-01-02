"""Bounded self-correction: counts and words the failures of a turn, so that the model may correct a step but not repeat it without end.

It never runs or approves anything: every retry is a normal tool call and passes the same permission and taint gates.
"""
import re
from pathlib import Path
from typing import Any, Container, Dict, Set

from src.agent.approvals import _only_reads
from src.agent.tools.base import ToolResult, _as_bool
from src.config.log import redact_secrets

MAX_TOOL_REPLIES = 3  # model replies in which one tool failed, without a success in between; its next call is refused
MAX_TURN_REPLIES = 5  # model replies of one turn in which anything failed
MAX_REASON_CHARS = 1500
MAY_HAVE_WORKED = ("the last try may already have worked", "ربما نجحت المحاولة السابقة")  # (English, Arabic)

# shortcut: both read the wording of the error; a phrase they miss is handled as an ordinary failure and every gate still
# applies. Add it here (and to the test) when one shows up.
_REFUSED_RE = re.compile(
    r"\brefusing to\b|^refused\b|\brefused (?:for '|this change|to turn)|\bprotected\b|turned off in ultron|\(\.env\) cannot be read"
    r"|\b(?:is|are) not (?:configured|installed|allowed)\b|not appear to be installed|authorization is missing|\bapi key\b"
    r"|must run as administrator|\b(?:permission|access)(?: is)? denied|blocked by (?:session|database)|cannot be (?:closed|scheduled)"
    r"|prompt-injection guard|ask the user to\b|^not (?:run|sent again):", re.IGNORECASE)
_UNCLEAR_RE = re.compile(r"timed? ?out|^not confirmed:|connection ?(?:reset|aborted)|closed connection|failed to (?:send|receive)", re.IGNORECASE)
_READ_ACTIONS = frozenset({"status", "battery", "now_playing", "wifi_status", "wifi_networks", "get", "history", "list", "get_rect",
                           "bluetooth_status", "bluetooth_devices"})
_LOOKUPS = frozenset({"whatsapp_read", "get_user_habits", "search_conversation_archive", "capture_camera", "recipe"})


class Recovery:
    """The failures of one turn. A turn that waits for an approval keeps its own and goes on with it."""

    def __init__(self, harmless: Container[str]) -> None:
        self._harmless = harmless  # tools that may run twice: reads and closing apps
        self.reply = 0  # number of the current model reply: failures of one reply (a batch) count once
        self.stopped = ""  # the tool whose call was refused; the turn ends
        self._failed: Dict[str, Set[int]] = {}
        self._turn_failed: Set[int] = set()
        self._unclear: Set[str] = set()

    def record(self, tool: str, args: Dict[str, Any], result: ToolResult) -> str:
        """Count a result. For a failure: "refused", "unclear" (it may have happened) or "" (worth a correction)."""
        harmless = self._is_harmless(tool, args)
        if result.success:
            self._failed.pop(tool, None)
            if not harmless:
                self._unclear.discard(tool)
            return ""
        self._failed.setdefault(tool, set()).add(self.reply)
        self._turn_failed.add(self.reply)
        if _REFUSED_RE.search(result.error or ""):
            return "refused"
        if harmless or not _UNCLEAR_RE.search(result.error or ""):
            return ""
        self._unclear.add(tool)
        return "unclear"

    def failures(self, tool: str) -> int:
        return len(self._failed.get(tool, ()))

    def spent(self, tool: str) -> bool:
        """No try is left for ``tool``. The current reply does not count, so the rest of its batch still runs."""
        return (len(self._failed.get(tool, set()) - {self.reply}) >= MAX_TOOL_REPLIES
                or len(self._turn_failed - {self.reply}) >= MAX_TURN_REPLIES)

    def may_repeat_action(self, tool: str, args: Dict[str, Any]) -> bool:
        """This call could do something a second time."""
        return tool in self._unclear and not self._is_harmless(tool, args)

    def is_action(self, tool: str, args: Dict[str, Any]) -> bool:
        """It changed something, so it belongs in a recipe: not a read, and not the use of a recipe."""
        return tool in ("app_close", "window_close", "switch_desktop") or not (tool in _LOOKUPS or self._is_harmless(tool, args))

    def _is_harmless(self, tool: str, args: Dict[str, Any]) -> bool:
        args = args or {}
        if tool == "terminal_execute":
            return str(args.get("shell") or "powershell").lower() != "cmd" and _only_reads(str(args.get("command") or ""))
        if tool == "capture_and_inspect_screen":
            return not _as_bool(args.get("send_to_telegram"))
        return tool in self._harmless or str(args.get("action") or "").strip().lower() in _READ_ACTIONS


def repeat_question(tool: str, args: Dict[str, Any]) -> str:
    name = Path(str((args or {}).get("path") or (args or {}).get("file_path") or "")).name
    return f"{tool.replace('_', ' ').capitalize()} again{f' ({name})' if name else ''}; {MAY_HAVE_WORKED[0]}"


def failure_reason(result: ToolResult) -> str:
    """What the model is told about a failure: exit code first, secrets removed before the cut, start and end kept."""
    out = result.output if isinstance(result.output, dict) else {}
    text = redact_secrets("\n".join(filter(None, (result.error, out.get("stdout"))))) or "no details"
    if len(text) > MAX_REASON_CHARS:
        text = f"{text[:MAX_REASON_CHARS // 2]} … {text[-MAX_REASON_CHARS // 2:]}"
    code = out.get("exit_code")
    return f"Error{'' if code is None else f' (exit code {code})'}: {text}"
