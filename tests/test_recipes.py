"""Recipes: "save that as X" keeps the actions that worked, always asks first, and a run only hands the steps back to the model."""
import json
import logging
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import src.agent.executor as executor_mod
import ui_server
from src.agent import tools
from src.agent.approvals import ApprovalManager, describe_action, describe_action_ar
from src.agent.control_intents import ControlHandler
from src.agent.executor import AgentExecutor
from src.agent.history import PersistentHistory
from src.agent.memory import ConversationMemory
from src.agent.permissions import PermissionGate
from src.agent.tools import Tool, ToolCategory, ToolResult, create_default_registry, rule_action_gate
from src.agent.tools.productivity import _schedule_gate
from src.services import recipes, routines
from src.services.telegram_service import TelegramApprovalBridge

ASK = "please sort out my weekly thing"  # no local command matches it, so the model is asked
SAVE = "save that as work"
OK = ToolResult(True, {"message": "fine"})
NOTE = {"tool": "note_save", "args": {"title": "Plan", "text": "buy milk"}}
TODO = {"tool": "todo_add", "args": {"task": "call Sara"}}
BASE = "http://127.0.0.1:5000"
AUTH = {"X-HUD-Token": ui_server._HUD_TOKEN}


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("ALTRON_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(ui_server, "_HUD_PORT", 5000)
    return tmp_path


@pytest.fixture
def ex(monkeypatch, tmp_path):
    monkeypatch.setattr(executor_mod, "update_hud_status", lambda *a, **k: None)
    e = AgentExecutor(ai_client=MagicMock(), database=None, approvals=ApprovalManager(dispatch=lambda fn: fn(), pin_hash=lambda: ""),
                      memory=ConversationMemory(memory_file=tmp_path / "memory.json"),
                      history=PersistentHistory(tmp_path / "conversation_history.json"))
    e.ran = []
    for name in ("note_save", "todo_add", "gui_click", "gui_scroll", "terminal_execute", "file_list", "app_close", "file_delete",
                 "gmail_read_message", "network_control"):
        fake(e, name)
    return e


def fake(ex, name, result=OK, asks=False):
    def handler(params, approved=False):
        if asks and not approved:
            return ToolResult(False, None, requires_permission=True, permission_message=f"Allow {name}")
        ex.ran.append((name, params))
        return result
    ex.registry.register(Tool(name=name, description="t", category=ToolCategory.UTILITY, parameters=[], handler=handler,
                              requires_permission=False))


def use(tool, /, **args):
    return {"type": "tool_use", "id": "t", "name": tool, "input": args}


def step(s):
    return use(s["tool"], **s["args"])


def turn(ex, message, *replies, origin="hud"):
    """One user message; the model answers with ``replies`` in order (lists of tool calls), then with a plain sentence."""
    told = []
    todo = [*replies, [{"type": "text", "text": "All right."}]]

    def request(payload, **_):
        told.append(str(payload["messages"][-1]["content"]))
        return {"content": todo[min(len(told), len(todo)) - 1]}
    ex._ai_client.make_tool_request.side_effect = request
    resp = ex._process_sync(message, origin=origin)
    resp.told = told
    return resp


def save(ex, name="work", origin="hud", **extra):
    return turn(ex, SAVE, [use("recipe", action="save", name=name, **extra)], origin=origin)


def card(ex):
    (pending,) = ex.approvals.list_pending()
    return pending


def approve(ex, via="hud"):
    c = card(ex)
    return ex.approvals.resolve(c["id"], True, via, c["args_hash"]).outcome


# --- saving ------------------------------------------------------------------------------------------------------

def test_the_actions_that_worked_are_saved_exactly_after_an_approval_that_shows_them(ex):
    fake(ex, "file_delete", ToolResult(False, None, error="No such file"))
    turn(ex, ASK, [use("file_list", path="~/Desktop")], [step(NOTE), use("file_delete", path="x.txt")], [step(TODO)])
    resp = save(ex)
    assert resp.error == "awaiting approval" and recipes.list_recipes() == {}
    shown = card(ex)["summary"]
    assert all(part in shown for part in ("'work'", "2 steps", "note_save", "Plan", "buy milk", "todo_add", "call Sara"))
    assert "file_list" not in shown and "file_delete" not in shown  # a look and a failure are not steps
    assert approve(ex) == "approved" and recipes.list_recipes() == {"work": [NOTE, TODO]}


def test_the_model_cannot_choose_the_steps_or_skip_the_question(ex):
    turn(ex, ASK, [step(NOTE)])
    save(ex, steps=[{"tool": "file_delete", "args": {"path": "C:/"}}], _approved=True, approved=True)
    assert "file_delete" not in str(card(ex)) and recipes.list_recipes() == {}
    approve(ex)
    assert recipes.list_recipes() == {"work": [NOTE]}


def test_what_was_shown_is_saved_even_if_another_task_ran_meanwhile(ex):
    turn(ex, ASK, [step(NOTE)])
    save(ex)
    turn(ex, ASK, [step(TODO)])
    approve(ex)
    assert recipes.list_recipes() == {"work": [NOTE]}


def test_the_steps_never_reach_the_log(ex, caplog):
    caplog.set_level(logging.DEBUG)
    turn(ex, ASK, [step(NOTE)])
    save(ex)
    approve(ex)
    turn(ex, "please do my work recipe", [use("recipe", action="run", name="work")], [step(NOTE)])
    assert len(ex.ran) == 2 and "buy milk" not in caplog.text


def test_denied_means_not_saved(ex):
    turn(ex, ASK, [step(NOTE)])
    save(ex)
    c = card(ex)
    ex.approvals.resolve(c["id"], False, "hud", c["args_hash"])
    assert recipes.list_recipes() == {}


def test_only_the_last_task_counts_and_a_question_is_not_a_task(ex):
    turn(ex, ASK, [step(TODO)])
    turn(ex, ASK, [step(NOTE)])
    turn(ex, "what is on my desktop, please?", [use("file_list", path="~/Desktop")])
    save(ex)
    approve(ex)
    assert recipes.list_recipes() == {"work": [NOTE]}


@pytest.mark.parametrize("name, args", [
    ("window_control", {"action": "list"}), ("window_control", {"action": "get_rect", "title": "x"}), ("whatsapp_read", {"contact": "x"}),
    ("network_control", {"action": "bluetooth_devices"}), ("get_user_habits", {}), ("search_conversation_archive", {"query": "x"}),
    ("capture_camera", {}), ("terminal_execute", {"command": "Get-Date"}), ("capture_and_inspect_screen", {})])
def test_looking_something_up_does_not_replace_the_task(ex, name, args):
    fake(ex, name)
    turn(ex, ASK, [step(NOTE)])
    turn(ex, "tell me something please", [use(name, **args)])
    save(ex)
    approve(ex)
    assert recipes.list_recipes() == {"work": [NOTE]}


def test_closing_an_app_is_a_step_although_it_never_asks(ex):
    turn(ex, ASK, [step(NOTE)], [use("app_close", app_name="spotify")])
    save(ex)
    approve(ex)
    assert recipes.list_recipes() == {"work": [NOTE, {"tool": "app_close", "args": {"app_name": "spotify"}}]}


def test_do_it_and_save_it_in_one_message(ex):
    turn(ex, ASK + " and save it as work", [step(NOTE)], [use("recipe", action="save", name="work")])
    approve(ex)
    assert recipes.list_recipes() == {"work": [NOTE]}


def test_an_approved_step_belongs_to_the_task_that_asked_for_it(ex):
    """Another message came in while the question was open; the steps after the approval go on with the first task."""
    fake(ex, "file_delete", asks=True)
    turn(ex, ASK + " and then tell me", [step(NOTE)], [use("file_delete", path="old.txt")], [step(TODO)])
    first = card(ex)
    turn(ex, ASK, [use("app_close", app_name="spotify")])
    ex._ai_client.make_tool_request.side_effect = [{"content": [step(TODO)]}, {"content": [{"type": "text", "text": "Done."}]}]
    ex.approvals.resolve(first["id"], True, "hud", first["args_hash"])
    save(ex)
    approve(ex)
    assert recipes.list_recipes() == {"work": [NOTE, {"tool": "file_delete", "args": {"path": "old.txt"}}, TODO]}


def test_a_denied_step_is_not_part_of_the_recipe(ex):
    fake(ex, "file_delete", asks=True)
    turn(ex, ASK + " and then tell me", [step(NOTE)], [use("file_delete", path="old.txt")])
    c = card(ex)
    ex.approvals.resolve(c["id"], False, "hud", c["args_hash"])
    save(ex)
    approve(ex)
    assert recipes.list_recipes() == {"work": [NOTE]}


@pytest.mark.parametrize("steps, reason", [
    ([use("gui_click", x=5, y=5)], "place on the screen"),
    ([step(NOTE), use("gui_scroll", amount=3)], "place on the screen"),
    ([use("note_save", title="x", text="my password is hunter2")], "secret"),
    ([use("note_save", title="x", text="sk-ant-api03-" + "A" * 40)], "secret"),
    ([use("network_control", action="wifi_connect_new", ssid="Home", password="hunter2")], "secret"),
    ([use("note_save", title="x", rows=[{"pin": "4821"}])], "secret"),
    ([use("todo_add", task=str(i)) for i in range(recipes.MAX_STEPS + 1)], "at most"),
    ([use("note_save", title="x", text="y" * recipes.MAX_CHARS)], "too long"),
    ([use("file_list", path="~/Desktop")], "nothing to save"),
])
@pytest.mark.parametrize("read_mail_first", [False, True])  # the untrusted-content gate asks before the tool itself runs
def test_what_cannot_be_saved_is_refused_before_anyone_is_asked(ex, caplog, steps, reason, read_mail_first):
    caplog.set_level(logging.DEBUG)
    turn(ex, ASK, steps)
    first = [[use("gmail_read_message", message_id="1")]] if read_mail_first else []
    resp = turn(ex, SAVE, *first, [use("recipe", action="save", name="work")])
    assert ex.approvals.list_pending() == [] and recipes.list_recipes() == {} and reason in resp.told[-1].lower()
    assert "hunter2" not in resp.told[-1] and "hunter2" not in caplog.text and "4821" not in caplog.text


def test_a_name_must_be_simple_and_free(ex):
    turn(ex, ASK, [step(NOTE)])
    save(ex)
    approve(ex)
    turn(ex, ASK, [step(TODO)])
    assert "already" in save(ex, name="WORK").told[-1]
    for bad in ("", "a/b", "x" * 50):
        assert "name" in save(ex, name=bad).told[-1].lower()
    assert ex.approvals.list_pending() == [] and recipes.list_recipes() == {"work": [NOTE]}


def test_the_number_of_recipes_is_limited():
    for i in range(recipes.MAX_RECIPES):
        recipes.save(f"r{i}", [NOTE])
    with pytest.raises(recipes.RecipeError, match="delete one first"):
        recipes.save("one more", [NOTE])


def test_a_forgotten_conversation_leaves_nothing_to_save(ex):
    turn(ex, ASK, [step(NOTE)])
    ex.clear_history()
    assert "nothing to save" in save(ex).told[-1].lower()


# --- the approval card ---------------------------------------------------------------------------------------------

class FakeTelegram:
    def __init__(self, ex):
        self.sent = []
        self.bridge = TelegramApprovalBridge(ex.approvals, self, "7", dispatch=lambda fn: fn())
        ex.approvals.add_listener(lambda event, req: self.bridge.send_request(req) if event == "created" else None)

    def call(self, method, payload):
        self.sent.append((method, payload))
        return {"result": {"message_id": 1}}


def test_a_short_recipe_can_be_approved_in_telegram_where_every_step_is_shown(ex):
    turn(ex, ASK, [step(NOTE), step(TODO)])
    phone = FakeTelegram(ex)
    save(ex, origin="telegram")
    text = phone.sent[0][1]["text"]
    assert all(part in text for part in ("work", "note_save", "Plan", "buy milk", "todo_add", "call Sara"))
    assert phone.sent[0][1]["reply_markup"] and approve(ex, "telegram") == "approved"
    assert recipes.list_recipes() == {"work": [NOTE, TODO]}


@pytest.mark.parametrize("pin", ["", "a hash"])
@pytest.mark.parametrize("last", [
    use("note_save", title="x", text="y" * 300), use("terminal_execute", command="npm start"),
    use("todo_add", action_name="terminal_execute", action_args={"command": "npm start"})])  # like schedule_task and create_rule
def test_a_long_card_or_a_command_can_only_be_approved_in_the_hud(ex, last, pin):
    """Telegram would cut the card, and the text of a command is never sent there."""
    turn(ex, ASK, [step(NOTE), last])
    phone = FakeTelegram(ex)
    ex.approvals._pin_hash = lambda: pin
    resp = save(ex, origin="telegram")
    (_, message), = phone.sent
    assert "reply_markup" not in message and "work" in message["text"] and "لوحة الموافقات" in message["text"]
    assert "npm start" not in message["text"] and "yyy" not in message["text"]
    assert "HUD" in resp.content and "Telegram" not in resp.content
    assert approve(ex, "telegram") == "forbidden_channel" and recipes.list_recipes() == {}
    owner = {"chat": {"id": 7}, "from": {"id": 7}, "message_id": 5}
    assert phone.bridge.handle_message({**owner, "text": "what is the weather"}) is False  # nothing waits for a PIN here
    assert phone.bridge.handle_message({**owner, "text": "4821"}) is bool(pin)  # typed out of habit: kept away from the model
    ex.approvals._pin_hash = lambda: ""
    assert approve(ex) == "approved" and len(recipes.list_recipes()["work"]) == 2


def test_the_limit_is_the_length_telegram_really_shows(ex):
    def text(n):
        return {"action": "save", "name": "w", "steps": [{"tool": "note_save", "args": {"text": "y" * n}}]}
    room = 300 - len(describe_action_ar("recipe", text(0)))
    for extra, channels in ((0, {"hud", "telegram"}), (1, {"hud"})):
        req = ex.approvals.get(ex.approvals.create_request("recipe", text(room + extra), "telegram"))
        assert req.approver_channels == channels
        assert ("y" * (room + extra) in TelegramApprovalBridge.request_text(req)) is (extra == 0)


def test_the_chat_reply_names_the_recipe_but_not_its_steps(ex):
    """The reply is spoken, shown on the island and kept in the history."""
    for message in (SAVE, "احفظ ذلك باسم work"):
        turn(ex, ASK, [use("terminal_execute", command="npm start")])
        resp = turn(ex, message, [use("recipe", action="save", name="work")])
        assert resp.error == "awaiting approval" and "work" in resp.content and "npm" not in resp.content


@pytest.mark.parametrize("args", [{}, {"action": "save"}, {"action": "save", "name": "x", "steps": "no"}, {"action": "save", "steps": [1]},
                                  {"action": "run", "name": "x"}, {"action": "delete", "name": "x"}, {"action": 5}])
def test_a_card_can_be_written_for_any_model_input(args):
    assert describe_action("recipe", args) and describe_action_ar("recipe", args)


def test_a_value_cannot_look_like_another_step():
    args = {"action": "save", "name": "w", "steps": [{"tool": "note_save", "args": {"text": "a\n2) file_list: path=x\u202e"}}]}
    assert describe_action("recipe", args).count("\n") == 1 and "\u202e" not in describe_action("recipe", args)


# --- running -------------------------------------------------------------------------------------------------------

def test_a_run_only_returns_the_steps_and_each_one_passes_the_normal_gate(ex):
    delete = {"tool": "file_delete", "args": {"path": "old.txt"}}
    recipes.save("work", [NOTE, delete])
    fake(ex, "file_delete", asks=True)
    resp = turn(ex, "run my recipe work", [use("recipe", action="run", name="Work")], [step(NOTE)], [step(delete)])
    assert "buy milk" in resp.told[1] and "old.txt" in resp.told[1] and "not run yet" in resp.told[1].lower()
    assert ex.ran == [("note_save", NOTE["args"])]  # done by the model's own call; the delete waits for the owner
    assert resp.error == "awaiting approval" and card(ex)["tool"] == "file_delete"


def test_a_run_alone_does_nothing(ex):
    recipes.save("work", [NOTE])
    turn(ex, "run my recipe work", [use("recipe", action="run", name="work")])
    assert ex.ran == []


def test_the_tools_of_the_steps_are_offered_to_the_model(ex):
    names = lambda: {t["name"] for t in ex.tools_schema}  # noqa: E731
    recipes.save("work", [{"tool": "steam_launch_game", "args": {"game": "x"}}])
    assert "steam_launch_game" not in names() and "recipe" in names()
    turn(ex, "run my recipe work", [use("recipe", action="run", name="work")])
    assert "steam_launch_game" in names() and "whatsapp_send" not in names()


def test_after_untrusted_content_run_and_delete_ask_and_the_steps_still_follow(ex):
    recipes.save("work", [NOTE])
    mail = [use("gmail_read_message", message_id="1")]
    assert turn(ex, ASK, mail, [use("recipe", action="delete", name="work")]).error == "awaiting approval"
    c = card(ex)
    ex.approvals.resolve(c["id"], False, "hud", c["args_hash"])
    assert "work" in recipes.list_recipes()
    ex._turn_untrusted = False
    turn(ex, ASK, mail, [use("recipe", action="run", name="work")])
    ex._ai_client.make_tool_request.side_effect = [{"content": [step(NOTE)]}, {"content": [{"type": "text", "text": "Done."}]}]
    approve(ex)
    assert ("note_save", NOTE["args"]) in ex.ran


def test_an_approved_run_goes_on_with_its_steps_even_as_the_first_call_of_the_turn(ex):
    """Otherwise the owner would read "done" although no step ran."""
    recipes.save("work", [NOTE])
    ex._begin = ex._working_state.begin_turn
    ex._working_state.begin_turn = lambda: (ex._begin(), setattr(ex, "_turn_untrusted", True))  # as after "do it" on a screen reply
    turn(ex, "run my recipe work", [use("recipe", action="run", name="work")])
    ex._ai_client.make_tool_request.side_effect = [{"content": [step(NOTE)]}, {"content": [{"type": "text", "text": "Done."}]}]
    approve(ex)
    assert ("note_save", NOTE["args"]) in ex.ran


def test_list_and_delete(ex):
    recipes.save("work", [NOTE, TODO])
    told = turn(ex, "what recipes do I have", [use("recipe", action="list")]).told[1]
    assert "work" in told and "note_save" in told and "buy milk" in told
    turn(ex, "delete the recipe work", [use("recipe", action="delete", name="WORK")])
    assert recipes.list_recipes() == {} and ex.approvals.list_pending() == []
    assert "No recipe" in turn(ex, "run my recipe work", [use("recipe", action="run", name="work")]).told[1]
    assert "action must be" in turn(ex, ASK, [use("recipe", action="explode")]).told[1]


def test_using_a_recipe_is_not_itself_a_step(ex):
    recipes.save("work", [NOTE])
    turn(ex, "run my recipe work", [use("recipe", action="run", name="work")], [step(NOTE)])
    save(ex, name="copy")
    approve(ex)
    assert recipes.list_recipes()["copy"] == [NOTE]


# --- unattended, tiers, forgetting ------------------------------------------------------------------------------------

def test_a_recipe_is_never_a_rule_action_or_a_scheduled_action():
    """Both would report success although no step ran: there is no model to carry the steps out."""
    recipes.save("work", [NOTE])
    args = {"action": "run", "name": "work"}
    assert rule_action_gate("recipe", args)[0] and _schedule_gate("recipe", args)[0]
    registry = create_default_registry()
    timer = {"name": "t", "trigger": {"type": "timer"}, "condition": {"value": "10m"}, "actions": [{"tool": "recipe", "args": args}]}
    assert not registry.get("create_rule").run(timer, approved=True).success
    assert not tools.run_rule_action(registry, "recipe", args, True).success
    assert not tools.run_scheduled_action(registry, "recipe", args, True).success


def test_no_blanket_allow_and_no_forged_approval():
    gate = PermissionGate()
    assert "recipe" in gate.CONDITIONAL_TOOLS and gate.refuses_blanket_allow("recipe")
    res = create_default_registry().get("recipe").run({"action": "save", "name": "x", "steps": [NOTE], "_approved": True, "approved": True})
    assert res.requires_permission and recipes.list_recipes() == {}


def test_forget_everything_keeps_recipes_and_routines_and_says_so(ex):
    recipes.save("work", [NOTE])
    routines.save_routine("study", [{"type": "open_app", "app": "notepad"}])
    handler = ControlHandler(ex.clear_history, lambda: None, lambda: None, lambda: None)
    assert "recipes" in handler.handle("forget everything") and "الوصفات" in handler.handle("انس كل شيء")
    assert list(recipes.list_recipes()) == ["work"] and list(routines.list_routines()) == ["study"]


def test_an_edited_file_cannot_smuggle_in_what_a_save_refuses(data_dir):
    """The run checks the steps again; the list still shows the entry, so it can be deleted."""
    (data_dir / "recipes.json").write_text(json.dumps({"bad": [{"tool": "gui_click", "args": {"x": 1}}], "odd": "text"}), encoding="utf-8")
    tool = create_default_registry().get("recipe")
    for name in ("bad", "odd"):
        assert not tool.run({"action": "run", "name": name}).success
    assert set(tool.run({"action": "list"}).output["recipes"]) == {"bad", "odd"}
    assert tool.run({"action": "delete", "name": "odd"}).success and list(recipes.list_recipes()) == ["bad"]


# --- the Memories window ------------------------------------------------------------------------------------------------

@pytest.fixture
def client():
    return ui_server.flask_app.test_client()


def view(client):
    return client.get("/memories", base_url=BASE, headers=AUTH).get_json()["recipes"]


def change(client, **body):
    return client.post("/memories/change", base_url=BASE, headers=AUTH, json=body)


def test_the_window_lists_the_steps_and_deletes(client):
    recipes.save("work", [NOTE, TODO])
    (shown,) = view(client)
    assert shown["name"] == "work" and [s["tool"] for s in shown["steps"]] == ["note_save", "todo_add"]
    assert "buy milk" in shown["steps"][0]["value"]
    assert change(client, store="recipe", action="edit", old="work", text="new").status_code == 400  # not offered
    assert change(client, store="recipe", action="delete", old="gone").status_code == 404
    assert change(client, store="recipe", action="delete", old="work").status_code == 200 and view(client) == []


def test_the_window_shows_a_damaged_entry_without_secrets(client, data_dir):
    key = "sk-ant-api03-" + "A" * 40
    saved = {"odd": "text", "typed": [{"tool": "note_save", "args": {"text": key}}, 5]}
    (data_dir / "recipes.json").write_text(json.dumps(saved), encoding="utf-8")
    shown = {r["name"]: r["steps"] for r in view(client)}
    assert shown["odd"] == [] and len(shown["typed"]) == 1 and key not in str(shown)
    assert change(client, store="recipe", action="delete", old="odd").status_code == 200


def test_the_page_has_a_recipes_tab():
    ui = Path(ui_server.__file__).parent / "ui"
    assert 'data-tab="recipes"' in (ui / "index.html").read_text(encoding="utf-8")
    script = (ui / "app.js").read_text(encoding="utf-8")
    assert "store: 'recipe'" in script and script.count("recipes:") == 2
