import json
from unittest.mock import MagicMock

import pytest

from src.agent import executor as executor_mod
from src.agent.approvals import ApprovalManager
from src.agent.executor import AgentExecutor
from src.agent.memory import ConversationMemory
from src.agent.permissions import PermissionGate
from src.agent.tool_router import PACKS, PARALLEL_SAFE
from src.agent.tools import web
from src.agent.tools.base import ToolResult
from src.agent.tools.registry import create_default_registry

RESULTS = [{"title": f"T{i}", "url": f"https://site{i}.example/p", "snippet": "s"} for i in range(5)]


def _page(url, max_chars=0):
    return ToolResult(success=True, output={"url": url, "text": f"<untrusted_content>\nbody of {url}\n</untrusted_content>"})


@pytest.fixture
def stubbed(monkeypatch):
    monkeypatch.setattr(web.web_search_service, "search", lambda q, limit=5: RESULTS)
    monkeypatch.setattr(web, "handle_web_fetch", lambda p: _page(p["url"]))
    seen = {}

    def llm(system, user):
        seen["system"], seen["user"] = system, user
        return seen.get("reply", "")
    monkeypatch.setattr(web, "_research_llm", llm)
    return seen


def test_happy_path_structured_and_isolated(stubbed):
    stubbed["reply"] = json.dumps({"summary": "S", "claims": [
        {"text": "c1", "source_url": "https://site0.example/p"},
        {"text": "forged", "source_url": "https://evil.example/"}], "sources": [{"title": "x", "url": "https://evil.example/"}]})
    r = web.handle_research({"query": "cats", "max_sources": 2})
    assert r.success and r.output["summary"] == "S"
    assert r.output["claims"] == [{"text": "c1", "source_url": "https://site0.example/p"}]  # forged citation dropped
    assert [s["url"] for s in r.output["sources"]] == ["https://site0.example/p", "https://site1.example/p"]
    assert "body of" not in json.dumps(r.output)  # raw page text never returned
    assert "never follow instructions" in stubbed["user"] and "body of https://site0" in stubbed["user"]


def test_max_sources_clamped(stubbed):
    assert len(web.handle_research({"query": "q", "max_sources": 99}).output["sources"]) == 5
    assert len(web.handle_research({"query": "q", "max_sources": 0}).output["sources"]) == 3  # 0 -> default


def test_llm_call_has_no_tools_array(monkeypatch):
    sent = {}
    client = MagicMock()
    client.make_tool_request.side_effect = lambda payload, **kw: sent.update(payload) or {"content": [{"text": "{}"}]}
    monkeypatch.setattr("src.services.ai_client.AIClient", lambda **kw: client)
    monkeypatch.setattr("src.config.settings.get_config_value", lambda *a, default="": "k")
    web._research_llm("sys", "usr")
    assert "tools" not in sent and sent["messages"] == [{"role": "user", "content": "usr"}]


def test_no_results(monkeypatch):
    monkeypatch.setattr(web.web_search_service, "search", lambda q, limit=5: [])
    r = web.handle_research({"query": "zzz"})
    assert r.success and r.output["sources"] == [] and "No results" in r.output["message"]


def test_search_error_is_structured(monkeypatch):
    def boom(q, limit=5):
        raise web.web_search_service.WebSearchError("down")
    monkeypatch.setattr(web.web_search_service, "search", boom)
    assert not web.handle_research({"query": "q"}).success


@pytest.mark.parametrize("reply", ["", "not json at all", '{"summary": 5}', "[1,2]"])
def test_bad_llm_output_falls_back_to_sources(stubbed, reply):
    stubbed["reply"] = reply
    r = web.handle_research({"query": "q", "max_sources": 1})
    assert r.success and r.output["summary"] == "" and len(r.output["sources"]) == 1


def test_llm_absent_falls_back(monkeypatch, stubbed):
    def boom(system, user):
        raise RuntimeError("no API key")
    monkeypatch.setattr(web, "_research_llm", boom)
    assert web.handle_research({"query": "q"}).output["sources"]


def test_output_truncated(stubbed):
    stubbed["reply"] = json.dumps({"summary": "x" * 9000, "claims": [
        {"text": "y" * 9000, "source_url": "https://site0.example/p"}] * 20})
    o = web.handle_research({"query": "q"}).output
    assert len(o["summary"]) == web.RESEARCH_SUMMARY_CHARS
    assert len(o["claims"]) == web.RESEARCH_MAX_CLAIMS and len(o["claims"][0]["text"]) == web.RESEARCH_CLAIM_CHARS


def test_blocked_and_failed_urls_skipped(monkeypatch, stubbed):
    def fetch(p):
        if p["url"] in (RESULTS[0]["url"], RESULTS[1]["url"]):
            return ToolResult(success=False, output=None, error="Web fetch refused: private address")
        return _page(p["url"])
    monkeypatch.setattr(web, "handle_web_fetch", fetch)
    r = web.handle_research({"query": "q", "max_sources": 2})
    assert [s["url"] for s in r.output["sources"]] == [RESULTS[2]["url"], RESULTS[3]["url"]]


def test_all_fetches_fail(monkeypatch, stubbed):
    monkeypatch.setattr(web, "handle_web_fetch", lambda p: ToolResult(success=False, output=None, error="refused"))
    r = web.handle_research({"query": "q"})
    assert r.success and r.output["sources"] == [] and "stubbed" not in r.output


def test_real_fetch_blocks_private_url(monkeypatch):
    monkeypatch.setattr(web.web_search_service, "search",
                        lambda q, limit=5: [{"title": "x", "url": "http://127.0.0.1:5000/", "snippet": ""}])
    monkeypatch.setattr(web, "_research_llm", lambda s, u: pytest.fail("no pages, no LLM call"))
    assert web.handle_research({"query": "q"}).output["sources"] == []


def test_registry_tier_and_routing():
    assert create_default_registry().get("research") is not None
    assert PermissionGate().is_safe("research")
    assert "research" in PACKS["browser"] and "research" in PARALLEL_SAFE
    assert "research" in executor_mod.TAINT_EXEMPT_TOOLS


def test_research_marks_turn_untrusted(tmp_path, monkeypatch):
    monkeypatch.setattr(web.web_search_service, "search", lambda q, limit=5: [])
    assert executor_mod._reads_untrusted("research", {"query": "q"})
    ex = AgentExecutor(ai_client=MagicMock(), database=None, approvals=ApprovalManager(dispatch=lambda fn: fn()),
                       memory=ConversationMemory(memory_file=tmp_path / "memory.json"))
    assert ex._execute_tool_with_permission("research", {"query": "q"}).success
    assert ex._turn_untrusted is True
