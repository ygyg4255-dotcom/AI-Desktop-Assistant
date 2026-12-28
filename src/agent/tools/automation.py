"""Watch rules ("when X happens, do Y"): validation, the permission gate and the tool handlers. The engine is src/agent/watcher.py.

A rule acts while nobody is there, so everything is decided when it is created: arguments are checked and frozen, and anything
that would need approval is approved then, in one card that lists every step."""
import copy
import os
import re
import time
from typing import TYPE_CHECKING, Any, Dict, Tuple

from src.agent.approvals import describe_action
from src.agent.permissions import PermissionGate, needs_approval_file_read
from src.agent.tools.base import ToolResult, _as_bool, _tool_error
from src.agent.tools.files import resolve_user_path
from src.agent.tools.productivity import _UNSCHEDULABLE, _schedule_gate
from src.agent.watcher import LOOK_TOOL, POWER_VERBS, Action, Rule, WatchError, get_watcher
from src.config.paths import is_network_path
from src.services.reminder_service import ReminderError, parse_when

if TYPE_CHECKING:  # annotation only; a runtime import would cycle with registry.py
    from src.agent.tools.registry import ToolRegistry

MODES = {
    "window": ("changed", "idle", "exited", "visual_llm"), "screen": ("changed", "idle", "visual_llm"),
    "process": ("exited",), "file": ("changed", "idle", "match"), "battery": ("below",), "timer": ("timer",),
}
MIN_INTERVAL = 5
MAX_TIMEOUT_MIN = 1440
MAX_CHECKS = 30   # pictures per rule that a caller may ask for; the default is 10
MAX_CHAIN = 3     # a rule that creates a rule that creates a rule
MAX_STEPS = 10    # actions of a rule, its chained rules included: they must all fit on the approval card
# shortcut: catches the usual catastrophic patterns like (a+)+, which would freeze all of Ultron (re holds the GIL); not all of them
_NESTED_REPEAT = re.compile(r"\([^)]*[*+{][^)]*\)[*+{]")


def _number(value: Any, default: int, low: int, high: int, name: str) -> int:
    try:
        return max(low, min(high, int(float(default if value in (None, "") else value))))
    except (TypeError, ValueError, OverflowError):
        raise WatchError(f"{name} must be a number.") from None


def rule_action_gate(name: str, args: Dict[str, Any]) -> Tuple[Any, bool]:
    """(error, needs approval at creation) for a rule's action. Like schedule_task, but the user can also approve the
    CONDITIONAL tools: the exact arguments are on the card."""
    if name == "window_control":  # by title it cannot hit whatever happens to be in front
        return (None if str(args.get("title") or "").strip() else "In a rule, window_control needs the window's title."), False
    if name == "power_control" and args.get("action") in POWER_VERBS:
        return None, True
    if name == "send_to_telegram":
        return None, bool(args.get("file_path"))
    if name in ("toggle_rule", "start_watch"):
        return f"{name} cannot be an action. To start another rule, use create_rule.", False
    err, needs = _schedule_gate(name, args)
    if err and name in PermissionGate.CONDITIONAL_TOOLS - _UNSCHEDULABLE - {"schedule_task"}:
        return None, True
    return err, needs


def _parse_condition(kind: str, mode: str, value: Any) -> Any:
    text = str("" if value is None else value).strip()
    if mode == "visual_llm":
        if not text:
            raise WatchError("condition.value must say what the picture has to show.")
        return text[:500]
    if mode == "match":
        if not text or _NESTED_REPEAT.search(text):
            raise WatchError("condition.value must be a keyword or a regex without nested repeats.")
        try:
            return re.compile(text, re.IGNORECASE)
        except re.error:  # a plain keyword such as "C++"
            return re.compile(re.escape(text), re.IGNORECASE)
    if mode == "below":
        if not text:
            raise WatchError("condition.value must be the battery percentage.")
        return _number(text.rstrip("%"), 0, 1, 99, "condition.value")
    if mode == "timer":
        now = time.time()
        try:  # a bare number is seconds
            return (parse_when(None, text, now) if re.fullmatch(r"\d+(\.\d+)?", text) else parse_when(text, now=now)) - now
        except ReminderError as err:
            raise WatchError(f"condition.value: {err}") from None
    return ""


def build_rule(params: Dict[str, Any], depth: int = 1) -> Tuple[Rule, bool]:
    """(validated rule, needs approval). Raises WatchError. Chained rules are checked now too, not when they start."""
    trigger, condition, actions = params.get("trigger"), params.get("condition") or {}, params.get("actions") or []
    if not isinstance(trigger, dict) or not isinstance(condition, dict) or not isinstance(actions, list):
        raise WatchError("trigger and condition must be objects and actions a list.")
    if depth > MAX_CHAIN:
        raise WatchError(f"Rules can be chained at most {MAX_CHAIN} deep.")
    kind = str(trigger.get("type") or "").strip().lower()
    if kind not in MODES:
        raise WatchError(f"trigger.type must be one of: {', '.join(MODES)}.")
    mode = str(condition.get("mode") or "").strip().lower()
    if len(MODES[kind]) == 1:
        mode = MODES[kind][0]
    if mode not in MODES[kind]:
        raise WatchError(f"For a {kind} trigger, condition.mode must be one of: {', '.join(MODES[kind])}.")
    target = str(trigger.get("target") or "").strip()
    needs = False
    if kind in ("window", "process", "file") and not target:
        raise WatchError(f"trigger.target is required for a {kind} trigger.")
    if kind == "file":
        if is_network_path(target):  # only looking at one sends the Windows credentials to that host
            raise WatchError("Files on a network share cannot be watched.")
        target = os.path.abspath(resolve_user_path(target))
        needs = needs_approval_file_read(target)

    parsed, one_shot = [], _as_bool(params.get("one_shot", True))
    for i, raw in enumerate(actions):
        if not isinstance(raw, dict) or not isinstance(raw.get("args") or {}, dict):
            raise WatchError("Each action must be an object with tool and args.")
        tool, args = str(raw.get("tool") or "").strip(), copy.deepcopy(raw.get("args") or {})
        if tool == "create_rule":
            ask = build_rule(args, depth + 1)[1]
        else:
            if tool == "power_control":
                args["action"] = str(args.get("action") or "").strip().lower()
            err, ask = rule_action_gate(tool, args)
            if err:
                raise WatchError(err)
        if tool == "power_control" and args["action"] in POWER_VERBS:
            if i < len(actions) - 1:
                raise WatchError(f"{args['action']} must be the last action.")
            one_shot = True
            if args["action"] != "sleep":  # Windows' own countdown, so "shutdown /a" can stop it
                args["delay_minutes"] = _number(args.get("delay_minutes"), 1, 1, MAX_TIMEOUT_MIN, "delay_minutes")
        ask = ask or _as_bool(raw.get("require_confirm", False))
        parsed.append(Action(tool, args, _number(raw.get("delay_sec"), 0, 0, 3600, "delay_sec"), ask))
        needs = needs or ask
    if depth == 1 and _count_steps(params) > MAX_STEPS:
        raise WatchError(f"A rule can have at most {MAX_STEPS} actions, chained rules included.")

    name = " ".join(str(params.get("name") or "").split())[:60] or f"{target or kind} {mode}"[:60]
    rule = Rule(
        name=name, kind=kind, mode=mode, target=target, value=_parse_condition(kind, mode, condition.get("value")),
        interval=_number(trigger.get("interval_sec"), 15, MIN_INTERVAL, 3600, "interval_sec"),
        idle_checks=_number(trigger.get("idle_checks"), 3, 1, 100, "idle_checks"),
        timeout_min=_number(trigger.get("timeout_min"), 60, 1, MAX_TIMEOUT_MIN, "timeout_min"),
        max_checks=_number(condition.get("max_checks"), 10, 1, MAX_CHECKS, "max_checks"),
        actions=parsed, one_shot=one_shot,
        arabic=bool(re.search("[\u0600-\u06ff]", f"{name} {condition.get('value') or ''}")))
    return rule, needs


def _count_steps(params: Dict[str, Any]) -> int:
    return sum(1 + (_count_steps(a.get("args") or {}) if a.get("tool") == "create_rule" else 0) for a in params.get("actions") or [])


def run_rule_action(registry: "ToolRegistry", name: str, args: Dict[str, Any], approved: bool) -> ToolResult:
    """Run one action of a rule that fired. Checks the gate again and never grants an approval that creation did not get."""
    tool = registry.get(name)
    err, needs = (None, False) if name == "create_rule" else rule_action_gate(name, args)  # create_rule checks itself
    if tool is None or err:
        return _tool_error(err or f"Unknown tool: {name}")
    if needs and not approved:
        return _tool_error("Not approved when the rule was created.")
    return tool.run(args, approved=approved or name in PermissionGate.SAFE_TOOLS)


def _view(rule: Rule) -> Dict[str, Any]:
    value = getattr(rule.value, "pattern", rule.value)
    out = {"id": rule.id, "name": rule.name, "enabled": rule.enabled, "trigger": {"type": rule.kind, "target": rule.target or None},
           "condition": {"mode": rule.mode, "value": value}, "actions": [a.tool for a in rule.actions], "one_shot": rule.one_shot,
           "elapsed_sec": max(0, int(get_watcher()._clock() - rule.started)), "last_check": rule.status}
    if rule.mode == "visual_llm":
        out["picture_checks"] = f"{rule.checks} of {rule.max_checks}"
    return out


def handle_create_rule(params: Dict[str, Any], approved: bool = False) -> ToolResult:
    try:
        rule, needs = build_rule(params)
        if needs and not approved:
            return ToolResult(success=False, output=None, requires_permission=True, is_dangerous=True,
                              permission_message=describe_action("create_rule", params))
        rule = get_watcher().add(rule)
    except WatchError as err:
        return _tool_error(str(err))
    seen = f" Watching the window '{rule.state['title']}'." if "title" in rule.state else ""
    lasts = "" if rule.kind == "timer" else f" It checks every {rule.interval} s and stops after {rule.timeout_min} min."
    return ToolResult(success=True, output={"rule": _view(rule), "message": (
        f"Active: {describe_action('create_rule', params)} ({rule.id}).{seen}{lasts} "
        f"It is lost if Ultron restarts. \"cancel {rule.id}\" stops it.")})


def handle_start_watch(params: Dict[str, Any], approved: bool = False) -> ToolResult:
    """create_rule that only notifies: ``condition`` is a mode word, or the value of the trigger's usual mode."""
    kind, condition = str(params.get("target_type") or "").strip().lower(), params.get("condition")
    if not isinstance(condition, dict):
        text = str(condition if condition is not None else "").strip()
        usual = {"window": "visual_llm", "screen": "visual_llm", "file": "match"}.get(kind, "")
        condition = {"mode": text.lower()} if text.lower() in MODES.get(kind, ()) else {"mode": usual, "value": text}
    target = params.get("target")
    picture = [{"tool": LOOK_TOOL, "args": {"send_to_telegram": True}}] if _as_bool(params.get("send_screenshot", True)) else []
    return handle_create_rule({
        "name": f"{os.path.basename(str(target or '')) or kind}: {condition.get('value') or condition.get('mode')}",
        "trigger": {"type": kind, "target": target, **{k: params.get(k) for k in ("interval_sec", "timeout_min", "idle_checks")}},
        "condition": condition, "actions": picture}, approved=approved)


def handle_list_rules(params: Dict[str, Any]) -> ToolResult:
    rules = [_view(r) for r in get_watcher().rules()]
    return ToolResult(success=True, output={"rules": rules, "message": f"{len(rules)} rule(s)." if rules else "No active rules."})


def handle_toggle_rule(params: Dict[str, Any]) -> ToolResult:
    try:
        rule, error = get_watcher().toggle(params.get("rule_id"), _as_bool(params.get("enabled")))
    except WatchError as err:
        return _tool_error(str(err))
    if error:
        return _tool_error(f"{rule.id} is disabled, but Windows did not cancel its shutdown: {error}")
    return ToolResult(success=True, output={"rule": _view(rule), "message": f"{rule.id} is {'on' if rule.enabled else 'off'}."})


def handle_delete_rule(params: Dict[str, Any]) -> ToolResult:
    wanted, watcher = str(params.get("rule_id") or "").strip().lower(), get_watcher()
    ids = [r.id for r in watcher.rules()] if wanted == "all" else [wanted]
    results = {rid: watcher.cancel(rid) for rid in ids}
    failed = [f"{rid}: {'no such rule' if error is None else error}" for rid, error in results.items() if error != ""]
    if failed:
        return _tool_error(f"Not deleted: {'; '.join(failed)}")
    return ToolResult(success=True, output={"deleted": ids, "message": f"Deleted: {', '.join(ids)}." if ids else "There were no rules."})
