"""Reminders, scheduled tasks, to-dos and notes."""
from typing import TYPE_CHECKING
from typing import Dict, Any
from datetime import datetime
from src.services.notes_service import NotesError, get_notes_service
from src.services.reminder_service import ReminderError, get_reminder_service, parse_when
from src.services.scheduler import SchedulerError, get_scheduler
from src.agent.permissions import needs_approval_power_control
from src.agent.tools.base import ToolResult, _as_bool, _tool_error

if TYPE_CHECKING:  # annotation only; a runtime import would cycle with registry.py
    from src.agent.tools.registry import ToolRegistry


# ---------------------------------------------------------------------------
# Reminders (SAFE tier): in-process scheduling only. Firing just speaks / logs / sends
# the stored text, so no approval is needed.
# ---------------------------------------------------------------------------

def handle_set_reminder(params: Dict[str, Any]) -> ToolResult:
    try:
        due = parse_when(params.get("time_or_delay"), params.get("delay_seconds"))
        rem = get_reminder_service().add(params.get("message", ""), due)
    except ReminderError as err:
        return ToolResult(success=False, output=None, error=str(err))
    return ToolResult(success=True, output={
        "id": rem.id, "due": rem.due_text(),
        "message": f"Reminder set for {rem.due_text()}: {rem.message}",
    })


def handle_list_reminders(params: Dict[str, Any]) -> ToolResult:
    items = [r.public_view() for r in get_reminder_service().list()]
    msg = f"{len(items)} pending reminder(s)." if items else "No pending reminders."
    return ToolResult(success=True, output={"reminders": items, "message": msg})


def handle_cancel_reminder(params: Dict[str, Any]) -> ToolResult:
    rid = str(params.get("reminder_id", "")).strip()
    if get_reminder_service().cancel(rid):
        return ToolResult(success=True, output={"message": f"Reminder {rid} cancelled."})
    return ToolResult(success=False, output=None, error=f"No pending reminder with id {rid!r}.")


# ---------------------------------------------------------------------------
# Scheduler (silent reminders + deferred actions). The permission gate is applied when the
# task is SCHEDULED: an action that would need approval now (shutdown, DANGEROUS tools) asks
# then, and the approval is stored with the task. Firing never speaks.
# ---------------------------------------------------------------------------

_UNSCHEDULABLE = frozenset({"gui_click", "gui_scroll", "window_control", "network_control", "clipboard_manager",
                            "move_window_to_desktop",  # it opens Task View over whatever the user is doing then
                            "recipe"})  # a run only returns its steps: unattended it would report success and do nothing


def _schedule_gate(name: str, args: Dict[str, Any]) -> tuple:
    """(error, needs_approval) for scheduling tool ``name``. Only SAFE tools, power_control and
    DANGEROUS tools (approval at scheduling time) can be deferred; CONDITIONAL ones cannot."""
    from src.agent.permissions import PermissionGate
    gate = PermissionGate
    if not name or name.startswith(("schedule_", "cancel_scheduled", "list_scheduled")):
        return "action_name must be a real tool (not a scheduler tool).", False
    if name == "power_control":
        return None, needs_approval_power_control(str(args.get("action", "")))
    # Unattended at fire time, so these always ask when scheduled (they auto-run only when the user is present).
    if name in _UNSCHEDULABLE:  # L-10: would act on whatever is on screen at fire time
        return f"The tool {name!r} cannot be scheduled.", False
    if name in gate.DANGEROUS_TOOLS or name in ("terminal_execute", "file_write", "file_copy", "gui_type", "gui_hotkey",
                                                "create_and_send_pdf"):
        return None, True
    if name in gate.SAFE_TOOLS:
        return None, False
    return f"The tool {name!r} cannot be scheduled.", False


def run_scheduled_action(registry: "ToolRegistry", name: str, args: Dict[str, Any], approved: bool) -> ToolResult:
    """Fire-time runner: re-checks the gate, never grants approval that scheduling did not obtain."""
    tool = registry.get(name)
    err, needs = _schedule_gate(name, args)
    if tool is None or err:
        return _tool_error(err or f"Unknown tool: {name}")
    if needs and not approved:
        return _tool_error("Not approved at scheduling time.")
    return tool.run(args, approved=approved)


def handle_schedule_task(params: Dict[str, Any], approved: bool = False) -> ToolResult:
    kind = str(params.get("kind") or "reminder").strip().lower()
    if kind not in ("reminder", "action"):
        return _tool_error("kind must be 'reminder' or 'action'.")
    try:
        due = parse_when(params.get("run_at_or_delay"))
    except ReminderError as err:
        return _tool_error(str(err))
    payload: Dict[str, Any] = {}
    if kind == "action":
        name, args = str(params.get("action_name") or "").strip(), params.get("action_args") or {}
        if not isinstance(args, dict):
            return _tool_error("action_args must be an object.")
        err, needs = _schedule_gate(name, args)
        if err:
            return _tool_error(err)
        if needs and not approved:
            return ToolResult(success=False, output=None, requires_permission=True, is_dangerous=True,
                              permission_message=f"Schedule {name}")
        payload = {"action_name": name, "action_args": args, "approved": bool(needs and approved)}
    try:
        task_id = get_scheduler().add(kind, str(params.get("title") or ""), due, payload)
    except SchedulerError as err:
        return _tool_error(str(err))
    when = datetime.fromtimestamp(due).strftime("%Y-%m-%d %H:%M")
    return ToolResult(success=True, output={"id": task_id, "message": f"Scheduled #{task_id} for {when}."})


def handle_list_scheduled_tasks(params: Dict[str, Any]) -> ToolResult:
    items = get_scheduler().list_pending()
    msg = f"{len(items)} pending task(s)." if items else "No pending scheduled tasks."
    return ToolResult(success=True, output={"tasks": items, "message": msg})


def handle_cancel_scheduled_task(params: Dict[str, Any]) -> ToolResult:
    try:
        hit = get_scheduler().cancel_matching(params.get("task_id_or_query", ""))[0]
    except SchedulerError as err:
        return _tool_error(str(err))
    return ToolResult(success=True, output={"message": f"Cancelled #{hit['id']}: {hit['title']}."})


# --- To-do list and quick notes ---------------------------------------

def handle_todo_add(params: Dict[str, Any]) -> ToolResult:
    try:
        item = get_notes_service().todo_add(params.get("task", ""), params.get("due") or None)
    except NotesError as err:
        return _tool_error(str(err))
    due = f" (due {item['due']})" if item["due"] else ""
    return ToolResult(success=True, output={"todo": item, "message": f"Added to-do {item['id']}: {item['task']}{due}."})


def handle_todo_list(params: Dict[str, Any]) -> ToolResult:
    try:
        items = get_notes_service().todo_list(include_done=_as_bool(params.get("include_done", False)))
    except NotesError as err:
        return _tool_error(str(err))
    msg = f"{len(items)} to-do item(s)." if items else "Nothing on the to-do list."
    return ToolResult(success=True, output={"todos": items, "message": msg})


def handle_todo_complete(params: Dict[str, Any]) -> ToolResult:
    try:
        item = get_notes_service().todo_complete(params.get("task_id", ""))
    except NotesError as err:
        return _tool_error(str(err))
    return ToolResult(success=True, output={"todo": item, "message": f"Marked '{item['task']}' as done."})


def handle_todo_delete(params: Dict[str, Any]) -> ToolResult:
    try:
        item = get_notes_service().todo_delete(params.get("task_id", ""))
    except NotesError as err:
        return _tool_error(str(err))
    return ToolResult(success=True, output={"message": f"Deleted to-do '{item['task']}'."})


def handle_note_save(params: Dict[str, Any]) -> ToolResult:
    try:
        note = get_notes_service().note_save(params.get("title", ""), params.get("content", ""))
    except NotesError as err:
        return _tool_error(str(err))
    return ToolResult(success=True, output={"note": {"id": note["id"], "title": note["title"]},
                                            "message": f"Saved note '{note['title']}'."})


def handle_note_list(params: Dict[str, Any]) -> ToolResult:
    try:
        notes = get_notes_service().note_list()
    except NotesError as err:
        return _tool_error(str(err))
    msg = f"{len(notes)} note(s)." if notes else "No notes saved."
    return ToolResult(success=True, output={"notes": notes, "message": msg})


def handle_note_read(params: Dict[str, Any]) -> ToolResult:
    try:
        note = get_notes_service().note_read(params.get("title_or_id", ""))
    except NotesError as err:
        return _tool_error(str(err))
    return ToolResult(success=True, output={"note": note, "message": f"Note '{note['title']}'."})
