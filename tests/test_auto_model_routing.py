from unittest.mock import MagicMock

import pytest

from src.agent import executor as executor_mod
from src.agent.executor import AgentExecutor
from src.agent.memory import ConversationMemory
from src.agent.tools.base import Tool, ToolCategory, ToolResult

SONNET, HAIKU = "claude-sonnet-test", "claude-haiku-test"
TEXT = {"content": [{"type": "text", "text": "ok"}]}


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.setattr(executor_mod, "update_hud_status", lambda *a, **k: None)
    monkeypatch.setattr(executor_mod, "match_local_intent", lambda *a, **k: None, raising=False)
    levels, sent = [], []

    def build(route="true", provider="anthropic", demote="3"):
        cfg = {"ALTRON_AUTO_ROUTE": route, "ALTRON_AUTO_ROUTE_DEMOTE_AFTER": demote,
               "AI_MODEL": SONNET, "AI_FAST_MODEL": HAIKU}
        monkeypatch.setattr(executor_mod, "get_config_value",
                            lambda *keys, default="", **k: next((cfg[x] for x in keys if x in cfg), default))
        monkeypatch.setattr(executor_mod, "classify_turn", lambda *a, **k: levels.pop(0))
        ai = MagicMock()
        ai._model = ai.model = SONNET
        ai.provider = provider
        ai.manual_model = None
        ai.make_tool_request.side_effect = lambda payload, **k: (sent.append(payload), TEXT)[1]
        ex = AgentExecutor(ai_client=ai, database=None, memory=ConversationMemory(memory_file=tmp_path / "m.json"))
        return ex, ai

    def run(ex, *lv):
        out = []
        for level in lv:
            levels.append(level)
            sent.clear()
            ex._process_sync("hello there")
            out.append(sent[0]["model"])
        return out
    return build, run, sent


def test_off_always_client_model(make):
    build, run, _ = make
    ex, _ = build(route="false")
    assert run(ex, "L2", "L3", "L2") == [SONNET] * 3
    assert "Current active model: " + SONNET in ex._get_system_prompt()


def test_l2_haiku_l3_promotes(make):
    build, run, _ = make
    ex, _ = build()
    assert run(ex, "L2", "L3", "L3") == [HAIKU, SONNET, SONNET]


def test_hysteresis_and_l3_reset(make):
    build, run, _ = make
    ex, _ = build(demote="3")
    assert run(ex, "L3", "L2", "L2", "L2", "L2") == [SONNET, SONNET, SONNET, HAIKU, HAIKU]
    ex2, _ = build(demote="3")
    assert run(ex2, "L3", "L2", "L2", "L3", "L2", "L2", "L2") == [SONNET] * 6 + [HAIKU]


def test_l1_does_not_touch_state(make):
    build, _, _ = make
    ex, _ = build(demote="2")
    ex._pick_model("L3")
    assert ex._pick_model("L1") == SONNET and ex._route_l2_streak == 0 and ex._route_on_primary


def test_non_anthropic_unchanged(make):
    build, run, _ = make
    ex, _ = build(provider="openai")
    assert run(ex, "L2", "L3") == [SONNET, SONNET]


def test_model_stable_across_tool_loop(make):
    build, run, sent = make
    ex, ai = build()
    ex.registry.register(Tool(name="system_info", description="t", category=ToolCategory.UTILITY, parameters=[],
                              handler=lambda p, approved=False: ToolResult(success=True, output={"m": "x"}),
                              requires_permission=False))
    use = {"content": [{"type": "tool_use", "id": "1", "name": "system_info", "input": {}}]}
    replies = [use, use, TEXT]
    ai.make_tool_request.side_effect = lambda payload, **k: (sent.append(payload), replies[len(sent) - 1])[1]
    run(ex, "L3")  # run() reads sent[0]; all iterations are in sent
    assert len(sent) == 3 and {p["model"] for p in sent} == {SONNET}


def test_resume_keeps_paused_model(make):
    build, _, sent = make
    ex, _ = build()
    ex._turn_level = "L3"
    ctx = {"user_message": "u", "origin": "local", "done": [], "level": "L2", "model": SONNET}
    ex._resume_after_approval(ctx, "t", ToolResult(success=True, output={}))
    assert sent[0]["model"] == SONNET  # an L2 resume would otherwise pick Haiku


def test_resume_ctx_stores_model(make):
    build, run, _ = make
    ex, _ = build()
    run(ex, "L3")
    assert ex._turn_model == SONNET


def test_system_prompt_cache_stable_when_on(make):
    build, run, sent = make
    ex, _ = build()
    assert "Current active model:" not in ex._get_system_prompt()
    run(ex, "L3")
    assert "Current active model:" not in sent[0]["system"]
    assert f"[Active model: {SONNET}]" in sent[0]["messages"][-1]["content"]
    first = sent[0]["system"]
    run(ex, "L2")
    assert sent[0]["system"] == first  # prefix identical across a Sonnet->Haiku-class switch


def test_ai_client_honours_payload_model():
    from src.services.ai_client import AIClient
    c = AIClient(api_key="k", model=SONNET)
    seen = {}
    c._dispatch_http_json = lambda url, h, p, *a: seen.update(p) or {}
    c.make_tool_request({"model": HAIKU, "messages": []})
    assert seen["model"] == HAIKU
    c.make_tool_request({"messages": []})
    assert seen["model"] == SONNET


def test_manual_model_sticks_over_auto_route(make):
    build, run, _ = make
    ex, ai = build()
    ai.manual_model = "claude-manual-test"
    assert run(ex, "L2", "L3", "L2") == ["claude-manual-test"] * 3


def test_set_active_model_pins_client(monkeypatch):
    from src.agent.tools import system
    from src.services.ai_client import AIClient
    client = AIClient(api_key="k", model="claude-sonnet-5-5")
    monkeypatch.setattr(system, "_model_client", client)
    assert system.handle_set_active_model({"model_name": "haiku"}).success
    assert client.manual_model == client.model
    client.update_config(model="claude-sonnet-5-5")
    assert client.manual_model is None
