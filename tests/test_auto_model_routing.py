from unittest.mock import MagicMock

import pytest

from src.agent import executor as executor_mod
from src.agent.approvals import ApprovalManager
from src.agent import complexity
from src.agent.complexity import TurnDecision, decide_turn
from src.agent.executor import AgentExecutor
from src.agent.memory import ConversationMemory
from src.agent.tools.base import Tool, ToolCategory, ToolResult
from src.services import model_router as router_mod
from src.services.model_router import ModelRouter

SONNET, HAIKU = "claude-sonnet-test", "claude-haiku-test"
TEXT = {"content": [{"type": "text", "text": "ok"}]}
REASON = {"L2": "default", "L3": "compound"}


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.setattr(executor_mod, "update_hud_status", lambda *a, **k: None)
    monkeypatch.setattr(executor_mod, "match_local_intent", lambda *a, **k: None, raising=False)
    levels, sent = [], []

    def build(route="true", provider="anthropic", demote="3"):
        cfg = {"ALTRON_AUTO_ROUTE": route, "ALTRON_AUTO_ROUTE_DEMOTE_AFTER": demote,
               "AI_MODEL": SONNET, "AI_FAST_MODEL": HAIKU}
        for mod in (executor_mod, router_mod):
            monkeypatch.setattr(mod, "get_config_value",
                                lambda *keys, default="", **k: next((cfg[x] for x in keys if x in cfg), default))
        monkeypatch.setattr(router_mod, "get_provider_config", lambda p: {"model": SONNET, "api_key": "k", "base_url": ""})

        def scripted(*_a, **_k):
            level = levels.pop(0)
            return TurnDecision(level, REASON[level])
        monkeypatch.setattr(complexity, "decide_turn", scripted)
        ai = MagicMock()
        ai._model = ai.model = SONNET
        ai.provider = provider
        ai.manual_model = None
        ai.make_tool_request.side_effect = lambda payload, **k: (sent.append(payload), TEXT)[1]
        router = ModelRouter(ai, provider)
        if provider != "anthropic":
            router._compat = ai  # the other provider's client, without a network
        ex = AgentExecutor(ai_client=router, database=None, memory=ConversationMemory(memory_file=tmp_path / "m.json"))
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


def test_l1_does_not_touch_state(make, monkeypatch):
    build, run, _ = make
    ex, _ = build(demote="2")
    run(ex, "L3")
    monkeypatch.setattr(complexity, "decide_turn", decide_turn)
    ex._ai_client.route("pause", local_intent_hit=True)  # must not count as one of the two chat turns
    assert [ex._ai_client.route("hello there").model for _ in range(2)] == [SONNET, HAIKU]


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


def _resume(ex, taint, model=HAIKU):
    ctx = {"user_message": "hello there", "origin": "local", "done": [], "level": "L2", "model": model, "taint": taint}
    ex._resume_after_approval(ctx, "t", ToolResult(success=True, output={}))


@pytest.mark.parametrize("taint,level,model", [
    ((True, True), "L3", SONNET), ((True, False), "L3", SONNET), ((False, False), "L2", HAIKU)])
def test_resume_escalates_only_when_tainted(make, monkeypatch, taint, level, model):
    build, _, sent = make
    ex, _ = build()
    monkeypatch.setattr(complexity, "decide_turn", decide_turn)  # the fixture stubs it
    _resume(ex, taint)
    assert (ex._turn_level, ex._turn_model, [p["model"] for p in sent]) == (level, model, [model])


def test_tainted_resume_with_auto_route_off_keeps_paused_model(make, monkeypatch):
    build, _, sent = make
    ex, _ = build(route="false")
    monkeypatch.setattr(complexity, "decide_turn", decide_turn)
    _resume(ex, (True, True))
    assert (ex._turn_level, sent[0]["model"]) == ("L3", HAIKU)


def test_tainted_resume_respects_manual_model(make, monkeypatch):
    build, _, sent = make
    ex, ai = build()
    monkeypatch.setattr(complexity, "decide_turn", decide_turn)
    ai.manual_model = ai._model = "claude-manual-test"  # set_active_model sets both
    _resume(ex, (True, True))
    assert (ex._turn_level, sent[0]["model"]) == ("L3", "claude-manual-test")


@pytest.mark.parametrize("first_tool,level,resumed_model", [("note_read", "L3", SONNET), ("file_list", "L2", HAIKU)])
def test_pause_approve_resume_end_to_end(make, monkeypatch, first_tool, level, resumed_model):
    """Read something, hit a gated tool, approve it: only the turn that read untrusted content moves to the primary."""
    build, _, sent = make
    ex, ai = build()
    monkeypatch.setattr(complexity, "decide_turn", decide_turn)
    ex._approvals = ApprovalManager(dispatch=lambda fn: fn())
    ran = []

    def handler(name, gated):
        def run(_params, approved=False):
            if gated and not approved:
                return ToolResult(success=False, output=None, requires_permission=True, permission_message="m")
            ran.append(name)
            return ToolResult(success=True, output={"m": "x"})
        return run
    for name, gated in ((first_tool, False), ("demo_gated", True)):
        ex.registry.register(Tool(name=name, description="t", category=ToolCategory.UTILITY, parameters=[],
                                  handler=handler(name, gated), requires_permission=gated))
    replies = [{"content": [{"type": "tool_use", "id": n, "name": n, "input": {}}]} for n in (first_tool, "demo_gated")] + [TEXT]
    ai.make_tool_request.side_effect = lambda payload, **k: (sent.append(payload), replies[len(sent) - 1])[1]
    assert ex._process_sync("hello there").error == "awaiting approval"
    assert (ex._turn_level, ran) == ("L2", [first_tool])
    ex.run_approved("demo_gated", {})
    assert ran == [first_tool, "demo_gated"]
    assert ([p["model"] for p in sent], ex._turn_level) == ([HAIKU, HAIKU, resumed_model], level)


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
    ai.manual_model = ai._model = "claude-manual-test"  # set_active_model sets both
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
