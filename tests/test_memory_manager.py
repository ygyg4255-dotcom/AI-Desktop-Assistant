"""Memory manager: the HUD view / edit / delete of facts, profile, habits and routines, the ``source`` column, "forget everything"."""
import json
import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import ui_server
from src.agent import memory_store
from src.agent.control_intents import CLEAR_MEMORY, FORGET_ALL, ControlHandler, match_control_intent
from src.agent.executor import AgentExecutor
from src.agent.history import PersistentHistory
from src.agent.memory import ConversationMemory
from src.agent.tools import create_default_registry
from src.services import habit_tracker, routines, user_profile

BASE = "http://127.0.0.1:5000"
AUTH = {"X-HUD-Token": ui_server._HUD_TOKEN}
CHANGE = "/memories/change"
SECRET = "my wifi password is hunter2"


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("ALTRON_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(ui_server, "_HUD_PORT", 5000)
    return tmp_path


@pytest.fixture
def client():
    return ui_server.flask_app.test_client()


@pytest.fixture
def store():
    return memory_store.get_store()


@pytest.fixture
def folder(tmp_path):
    path = tmp_path.parent / f"{tmp_path.name}-project"  # outside the data dir, which is a sensitive location
    path.mkdir()
    return path


def view(client):
    return client.get("/memories", base_url=BASE, headers=AUTH).get_json()


def change(client, **body):
    return client.post(CHANGE, base_url=BASE, headers=AUTH, json=body)


def by_id(store):
    return {m["id"]: m for m in store.list()}


# --- source column ---------------------------------------------------------------------------

def test_an_older_database_gets_the_column_and_keeps_its_rows(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as c:
        c.executescript(memory_store._SCHEMA.replace(", source TEXT", ""))
        c.execute("INSERT INTO memories(kind,text,created) VALUES('fact','My cat is called Pixel',1.0)")
    c.close()
    for _ in range(2):  # opening it again must not add the column twice
        old = memory_store.MemoryStore(path)
    (row,) = old.list()
    assert (row["text"], row["created"], row["source"]) == ("My cat is called Pixel", 1.0, "unknown")
    assert old.search("Pixel")
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT source FROM memories").fetchone() == (None,)  # stored as unknown, not guessed
    c.close()


def test_threads_opening_an_older_database_together_all_succeed(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as c:
        c.executescript(memory_store._SCHEMA.replace(", source TEXT", ""))
    c.close()
    with ThreadPoolExecutor(8) as pool:
        stores = list(pool.map(lambda _: memory_store.MemoryStore(path), range(8)))
    assert stores[-1].add("fact", "My cat is called Pixel", "chat")


def test_each_writer_records_its_source(client, store):
    assert create_default_registry().execute("remember", text="I like green tea", kind="pref").success
    assert client.post("/memories", base_url=BASE, headers=AUTH, json={"kind": "fact", "text": "Laptop runs Windows"}).status_code == 200
    AgentExecutor._log_outcome("open the zebra app", ["app_open ok"])
    assert {m["kind"] + ":" + m["source"] for m in view(client)["memories"]} == {"pref:chat", "fact:hud", "outcome:automatic"}


# --- the route's gate ------------------------------------------------------------------------

def test_change_route_needs_the_token_json_and_loopback(client, store):
    mem_id = store.add("fact", "My cat is called Pixel")
    body = {"store": "memory", "action": "delete", "id": mem_id, "old": "My cat is called Pixel"}
    assert client.post(CHANGE, base_url=BASE, json=body).status_code == 401
    assert client.post(CHANGE, base_url=BASE, headers=AUTH, data=json.dumps(body), content_type="text/plain").status_code == 415
    assert client.post(CHANGE, base_url=BASE, headers=AUTH, json=body, environ_base={"REMOTE_ADDR": "192.168.1.9"}).status_code == 403
    assert len(store.list()) == 1


@pytest.mark.parametrize("bad", [
    {"store": "settings"}, {"action": "clear"}, {"old": ""}, {"old": 5}, {"extra": 1}, {"id": "1"}, {"id": True}, {"id": 2 ** 70},
    {"action": "edit"}, {"action": "edit", "text": "  "}, {"action": "edit", "text": ["x"]},
    {"store": "step", "routine": "Study"},  # a single step can be edited, not deleted
])
def test_change_route_rejects_malformed_requests(client, store, bad):
    mem_id = store.add("fact", "My cat is called Pixel")
    body = {"store": "memory", "action": "delete", "id": mem_id, "old": "My cat is called Pixel", **bad}
    assert change(client, **body).status_code == 400
    assert len(store.list()) == 1


# --- facts and preferences -------------------------------------------------------------------

def test_editing_a_fact_changes_only_that_row(client, store):
    work = store.add("fact", "My work projects folder is on drive D")
    other = store.add("fact", "The printer is upstairs")
    before = by_id(store)
    # Nearly the same words as the first fact: ``add`` would merge the two.
    r = change(client, store="memory", action="edit", id=other, old="The printer is upstairs", text="My music projects folder is on drive E")
    assert r.status_code == 200
    after = by_id(store)
    assert after[work] == before[work] and set(after) == {work, other}
    assert (after[other]["text"], after[other]["source"]) == ("My music projects folder is on drive E", "hud")
    assert store.search("printer upstairs") == [] and store.search("music drive")[0]["id"] == other


def test_a_row_that_changed_since_the_page_loaded_is_left_alone(client, store):
    gone = store.add("fact", "My cat is called Pixel")
    store.clear()
    assert store.add("fact", "The printer is upstairs") == gone  # SQLite gives the same id to a new memory
    for body in ({"action": "delete"}, {"action": "edit", "text": "My cat is called Rex"}):
        assert change(client, store="memory", id=gone, old="My cat is called Pixel", **body).status_code == 404
    assert [m["text"] for m in store.list()] == ["The printer is upstairs"]


def test_task_log_entries_can_be_deleted_but_not_edited(client, store):
    mem_id = store.add("outcome", "open the zebra app: ok", "automatic")
    item = {"store": "memory", "id": mem_id, "old": "open the zebra app: ok"}
    assert change(client, action="edit", text="something else entirely", **item).status_code == 404
    assert change(client, action="delete", **item).status_code == 200 and store.list() == []


# --- profile ---------------------------------------------------------------------------------

def test_profile_lines_are_edited_and_deleted_one_at_a_time(client, data_dir):
    for line in ("Lives in Riyadh", "Prefers Arabic replies", "Projects are in D:/work"):
        user_profile.update_profile(line)
    assert change(client, store="profile", action="edit", old="Prefers Arabic replies", text="Prefers\nEnglish replies").status_code == 200
    assert view(client)["profile"] == ["Lives in Riyadh", "Prefers English replies", "Projects are in D:/work"]
    assert change(client, store="profile", action="delete", old="Lives in Riyadh").status_code == 200
    assert change(client, store="profile", action="delete", old="Lives in Riyadh").status_code == 404
    assert (data_dir / "profile.md").read_text(encoding="utf-8") == "Prefers English replies\nProjects are in D:/work"


def test_profile_edit_keeps_the_size_limit(client):
    user_profile.update_profile("short line")
    r = change(client, store="profile", action="edit", old="short line", text="x" * (user_profile.MAX_PROFILE_CHARS + 1))
    assert r.status_code == 400 and view(client)["profile"] == ["short line"]


def test_a_secret_typed_into_the_profile_file_is_hidden_but_can_be_deleted(client, data_dir):
    key = "sk-ant-api03-" + "A" * 40
    (data_dir / "profile.md").write_text(f"Lives in Riyadh\nkey {key}", encoding="utf-8")
    shown = view(client)["profile"]
    assert key not in str(shown) and len(shown) == 2
    assert change(client, store="profile", action="delete", old=shown[1]).status_code == 200
    assert (data_dir / "profile.md").read_text(encoding="utf-8") == "Lives in Riyadh"


# --- habits ----------------------------------------------------------------------------------

def test_rewording_a_habit_keeps_its_counts(client):
    for habit in ("opens VS Code", "opens VS Code", "drinks tea"):
        habit_tracker.log_habit(habit)
    assert change(client, store="habit", action="edit", old="opens VS Code", text="opens Cursor").status_code == 200
    habits = {h["habit"]: h["count"] for h in view(client)["habits"]}
    assert habits == {"opens Cursor": 2, "drinks tea": 1}
    r = change(client, store="habit", action="edit", old="opens Cursor", text="Drinks Tea")  # would make two of the same
    assert r.status_code == 400 and {h["habit"] for h in habit_tracker.get_habits()} == set(habits)
    assert change(client, store="habit", action="delete", old="drinks tea").status_code == 200
    assert [h["habit"] for h in habit_tracker.get_habits()] == ["opens Cursor"]


def test_a_locked_file_is_not_overwritten_and_hides_only_its_own_section(client, store, data_dir, monkeypatch):
    habit_tracker.log_habit("drinks tea")
    store.add("fact", "My cat is called Pixel")
    path = data_dir / "habits.json"
    before, real = path.read_bytes(), Path.read_text

    def locked(self, *a, **k):
        if self == path:
            raise PermissionError(13, "in use")
        return real(self, *a, **k)
    with monkeypatch.context() as m:
        m.setattr(Path, "read_text", locked)
        assert change(client, store="habit", action="delete", old="drinks tea").status_code == 500
        shown = view(client)
    assert shown["habits"] is None and len(shown["memories"]) == 1 and shown["profile"] == []
    assert path.read_bytes() == before


# --- routines --------------------------------------------------------------------------------

@pytest.fixture
def study(folder):
    routines.save_routine("Study", [{"type": "open_folder", "path": str(folder), "in_editor": True},
                                    {"type": "open_url", "url": "https://example.com/a"}])
    return str(folder)


def test_routines_can_be_renamed_and_deleted(client, study):
    routines.save_routine("Games", [{"type": "open_app", "app": "steam"}])
    steps = routines.get_routine("Study")[1]
    assert change(client, store="routine", action="edit", old="Study", text="games").status_code == 400  # taken
    assert change(client, store="routine", action="edit", old="Study", text="a/b").status_code == 400
    assert change(client, store="routine", action="edit", old="Study", text="Deep work").status_code == 200
    assert routines.get_routine("Deep work")[1] == steps and routines.get_routine("Study") is None
    assert change(client, store="routine", action="delete", old="Deep work").status_code == 200
    assert view(client)["routines"] == [{"name": "Games", "steps": [{"type": "open_app", "value": "steam"}]}]


def test_editing_a_step_keeps_the_others_and_applies_the_save_checks(client, study, tmp_path):
    step = {"store": "step", "action": "edit", "routine": "Study", "id": 1, "old": "https://example.com/a"}
    for refused in ("file:///c:/x", "javascript:alert(1)", "https://user:pw@example.com/"):
        assert change(client, text=refused, **step).status_code == 400
    folder_step = {**step, "id": 0, "old": study}
    for refused in (str(tmp_path), r"\\server\share", study + "-missing"):  # the data dir is sensitive
        assert change(client, text=refused, **folder_step).status_code == 400
    assert change(client, text="https://example.com/b", **{**step, "id": 7}).status_code == 404
    assert change(client, text="https://example.com/b", **{**step, "old": "https://other.example"}).status_code == 404
    assert routines.get_routine("Study")[1][1]["url"] == "https://example.com/a"
    assert change(client, text="https://example.com/b", **step).status_code == 200
    assert routines.get_routine("Study")[1] == [{"type": "open_folder", "path": study, "in_editor": True},
                                                {"type": "open_url", "url": "https://example.com/b"}]


# --- secrets ---------------------------------------------------------------------------------

def test_secret_looking_text_is_refused_everywhere_and_never_repeated(client, store, study, caplog):
    caplog.set_level(logging.DEBUG)
    mem_id = store.add("fact", "My cat is called Pixel")
    user_profile.update_profile("Lives in Riyadh")
    habit_tracker.log_habit("drinks tea")
    before = view(client)
    items = [{"store": "memory", "id": mem_id, "old": "My cat is called Pixel"}, {"store": "profile", "old": "Lives in Riyadh"},
             {"store": "habit", "old": "drinks tea"}, {"store": "routine", "old": "Study"},
             {"store": "step", "routine": "Study", "id": 1, "old": "https://example.com/a"}]
    replies = [change(client, action="edit", text=SECRET, **item) for item in items]
    replies.append(client.post("/memories", base_url=BASE, headers=AUTH, json={"kind": "fact", "text": SECRET}))
    assert [r.status_code for r in replies] == [400] * 6
    assert view(client) == before
    assert not any("hunter2" in r.get_data(as_text=True) for r in replies) and "hunter2" not in caplog.text


def test_changes_are_logged_without_their_text(client, store, caplog):
    caplog.set_level(logging.DEBUG)
    mem_id = store.add("fact", "My cat is called Pixel")
    assert change(client, store="memory", action="edit", id=mem_id, old="My cat is called Pixel", text="My cat is called Rex").status_code == 200
    assert "edit" in caplog.text and "Pixel" not in caplog.text and "Rex" not in caplog.text


# --- "forget everything" ---------------------------------------------------------------------

@pytest.fixture
def saved(store, data_dir, study):
    store.add("fact", "My cat is called Pixel")
    user_profile.update_profile("Lives in Riyadh")
    habit_tracker.log_habit("drinks tea")
    (data_dir / "habits.json.corrupt-1").write_text("[{old habits", encoding="utf-8")
    ex = AgentExecutor(ai_client=MagicMock(), database=None, memory=ConversationMemory(memory_file=data_dir / "memory.json"),
                       history=PersistentHistory(data_dir / "conversation_history.json"))
    return ControlHandler(ex.clear_history, lambda: None, lambda: None, lambda: None)


@pytest.mark.parametrize("text", ["forget everything", "Ultron, forget everything please", "انس كل شيء", "انسَ كل شيء", "انسى كل شيء"])
def test_forget_everything_also_clears_profile_and_habits_but_keeps_routines(saved, store, data_dir, text):
    assert match_control_intent(text) == FORGET_ALL
    saved.handle(text)
    assert store.list() == [] and user_profile.read_profile() == "" and habit_tracker.get_habits() == []
    assert not list(data_dir.glob("profile.md*")) and not list(data_dir.glob("habits.json*"))
    assert list(routines.list_routines()) == ["Study"]


@pytest.mark.parametrize("text", ["clear history", "forget the last session", "clear memory", "امسح الذاكرة"])
def test_the_narrower_commands_keep_profile_and_habits(saved, store, text):
    assert match_control_intent(text) == CLEAR_MEMORY
    saved.handle(text)
    assert store.list() == [] and user_profile.read_profile() == "Lives in Riyadh" and len(habit_tracker.get_habits()) == 1


@pytest.mark.parametrize("name", ["profile.md", "habits.json"])
def test_forget_everything_does_not_claim_success_when_a_file_is_locked(saved, monkeypatch, name):
    real = Path.unlink

    def locked(self, *a, **k):
        if self.name == name:
            raise PermissionError("in use")
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "unlink", locked)
    reply = saved.handle("forget everything")
    assert "couldn't" in reply and "Done" not in reply


def test_forget_everything_does_not_claim_success_when_the_memories_stay(saved, store, monkeypatch):
    def locked():
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(store, "clear", locked)
    assert "couldn't" in saved.handle("forget everything")
