"""Manual model switch, 20-message window, on-demand archive, habit tracking, verified flag."""
import json

import pytest

from src.agent import tools as T
from src.agent.tools import system as system_tools
from src.config.settings import DEFAULT_FAST_MODEL, DEFAULT_MODEL
from src.services import habit_tracker, memory_service
from tests.test_history_memory import make_agent


@pytest.fixture(autouse=True)
def _data(tmp_path, monkeypatch):
    monkeypatch.setenv("ALTRON_DATA_DIR", str(tmp_path))


class StubClient:
    provider = "anthropic"

    def __init__(self):
        self.model = DEFAULT_MODEL

    def update_config(self, model=None, **_):
        self.model = model


def _say(ai, text="ok"):
    ai.make_tool_request.return_value = {"content": [{"type": "text", "text": text}]}


# (a) no auto switching, manual switch keeps history
def test_model_never_changes_by_itself_and_manual_switch_keeps_history(tmp_path, monkeypatch):
    ex, ai = make_agent(tmp_path, monkeypatch)
    client = StubClient()
    system_tools.register_model_client(client)
    _say(ai)
    for i in range(3):
        ex._process_sync(f"turn {i}")
    assert client.model == DEFAULT_MODEL  # no auto escalation or downgrade
    before = ex.memory.get_recent_messages()
    r = ex.registry.execute("set_active_model", model_name="haiku")
    assert r.success and client.model == DEFAULT_FAST_MODEL and DEFAULT_FAST_MODEL in r.output["message"]
    assert ex.memory.get_recent_messages() == before
    assert not ex.registry.execute("set_active_model", model_name="gpt").success


# (b) sliding window
def test_only_last_twenty_messages_are_sent(tmp_path, monkeypatch):
    ex, ai = make_agent(tmp_path, monkeypatch)
    _say(ai, "reply")
    for i in range(15):
        ex._process_sync(f"question {i}")
    sent = ai.make_tool_request.call_args[0][0]["messages"]
    assert len(sent) == 20
    assert sent[-1]["content"].endswith("question 14")
    assert any(m["role"] == "assistant" and "reply" in str(m["content"]) for m in sent)  # local replies kept
    assert not any("question 0" in str(m["content"]) for m in sent)


# (c) archive: written every turn, searched only on demand, never in the prompt
def test_archive_is_written_searched_on_demand_and_not_in_prompt(tmp_path, monkeypatch):
    ex, ai = make_agent(tmp_path, monkeypatch)
    _say(ai, "pineapple pizza is fine")
    for i in range(12):
        ex._process_sync(f"filler {i}")
    ex._process_sync("remember zebracrossing")
    lines = [json.loads(x) for x in (tmp_path / "conversations_archive.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 26 and set(lines[0]) == {"ts", "role", "text"}  # nothing dropped past the 10-msg window
    assert "filler 0" not in str(ai.make_tool_request.call_args[0][0]["messages"])
    assert "filler 0" not in ex._get_system_prompt()
    r = ex.registry.execute("search_conversation_archive", query="filler 0", limit=20)
    assert r.success and r.output["matches"][-1]["text"] == "filler 0"
    assert memory_service.search("nothing-like-this") == []


# (d) habits persist
def test_habits_persist_and_count():
    habit_tracker.log_habit("opens VS Code every morning", "app")
    habit_tracker.log_habit("Opens VS Code every morning")
    habit_tracker.log_habit("likes jazz", "preference")
    top = habit_tracker.get_habits()
    assert top[0]["habit"].lower() == "opens vs code every morning" and top[0]["count"] == 2
    assert sum(top[0]["times"].values()) == 2
    assert system_tools.handle_get_user_habits({}).output["habits"][1]["habit"] == "likes jazz"
    assert not system_tools.handle_log_habit({"habit": "my key is sk-ant-api03-" + "A" * 40}).success


# verified flag
def test_verified_flag_on_verified_tools(tmp_path, monkeypatch):
    ex, _ = make_agent(tmp_path, monkeypatch)
    res = ex._execute_tool("file_write", {"path": str(tmp_path / "v.txt"), "content": "hi"}, approved=True)
    assert res.success and res.output["verified"] is True


# Stage 2: profile.md, 20-message window, active model line
def test_profile_is_injected_after_persona_and_capped(tmp_path, monkeypatch):
    ex, ai = make_agent(tmp_path, monkeypatch)
    assert "User profile" not in ex._get_system_prompt()  # missing file == empty
    assert ex.registry.execute("update_user_profile", text="My projects live in D:\\work").success
    assert ex.registry.execute("update_user_profile", text="I prefer Arabic replies").success
    assert (tmp_path / "profile.md").read_text(encoding="utf-8") == "My projects live in D:\\work\nI prefer Arabic replies"
    prompt = ex._get_system_prompt()
    assert "D:\\work" in prompt and "Arabic replies" in prompt
    assert prompt.index("User profile") < prompt.index("Primary Desktop path")  # inside the cached prefix, before volatile parts
    r = ex.registry.execute("update_user_profile", text="x" * 1501)
    assert not r.success and "1500" in str(r.error)
    assert len((tmp_path / "profile.md").read_text(encoding="utf-8")) <= 1500
    assert ex.registry.execute("update_user_profile", text="short", replace=True).success
    assert (tmp_path / "profile.md").read_text(encoding="utf-8") == "short"


def test_window_keeps_twenty_and_archive_keeps_all(tmp_path, monkeypatch):
    ex, ai = make_agent(tmp_path, monkeypatch)
    _say(ai, "reply")
    for i in range(15):
        ex._process_sync(f"question {i}")
    assert len(ex.memory.get_recent_messages()) == 20
    assert len((tmp_path / "conversations_archive.jsonl").read_text(encoding="utf-8").splitlines()) >= 30


def test_active_model_line_follows_set_active_model(tmp_path, monkeypatch):
    from src.agent import executor as executor_mod
    real_get = executor_mod.get_config_value
    # auto-routing moves the model line out of the system prompt; keep it off whatever .env says
    monkeypatch.setattr(executor_mod, "get_config_value",
                        lambda *keys, **k: "false" if keys[:1] == ("ALTRON_AUTO_ROUTE",) else real_get(*keys, **k))
    ex, ai = make_agent(tmp_path, monkeypatch)
    client = StubClient()
    ex._ai_client = client
    system_tools.register_model_client(client)
    assert ex._get_system_prompt().endswith(f"Current active model: {DEFAULT_MODEL}")
    assert ex.registry.execute("set_active_model", model_name="haiku").success
    assert ex._get_system_prompt().endswith(f"Current active model: {client.model}")
    assert client.model != DEFAULT_MODEL
