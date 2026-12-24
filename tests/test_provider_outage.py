"""AI provider outage / network drop: every failure becomes a clear reply, never a crash, a stuck HUD phase,
a held lock or a user message without an answer. No real network."""
import socket
import threading
import time
import urllib.error
from unittest.mock import MagicMock

import pytest

from src.agent.approvals import ApprovalManager
from src.agent.executor import AgentExecutor, MalformedModelResponse, describe_provider_error
from src.agent.memory import ConversationMemory
from src.agent.tools import Tool, ToolCategory, ToolResult
from src.services import ai_client as ai_mod
from src.services.ai_client import RETRYABLE_HTTP, AIClient
from src.services.hud_status import get_hud_status
from src.services.model_router import ModelRouter


def text(t):
    return {"content": [{"type": "text", "text": t}]}


def tool_use(name, inp=None):
    return {"content": [{"type": "tool_use", "id": "t1", "name": name, "input": {} if inp is None else inp}]}


@pytest.fixture
def ex(tmp_path):
    e = AgentExecutor(ai_client=MagicMock(), database=None, approvals=ApprovalManager(dispatch=lambda fn: fn()),
                      memory=ConversationMemory(memory_file=tmp_path / "memory.json"))
    e.ran = []

    def handler(params, approved=False):
        e.ran.append(dict(params))
        return ToolResult(success=True, output={"message": "closed"})
    e.registry.register(Tool(name="app_close", description="t", category=ToolCategory.UTILITY, parameters=[],
                             handler=handler, requires_permission=False))

    def crashing(params, approved=False):
        raise RuntimeError("handler exploded")
    e.registry.register(Tool(name="media_control", description="t", category=ToolCategory.UTILITY, parameters=[],
                             handler=crashing, requires_permission=False))
    return e


def roles(e):
    return [m["role"] for m in e.memory.get_recent_messages(limit=50)]


# --- executor: every failure kind -------------------------------------------------

@pytest.mark.parametrize("err, expect", [
    (ConnectionError("Connection error: [Errno 11001] getaddrinfo failed"), "can't reach"),
    (urllib.error.URLError("network is unreachable"), "can't reach"),
    (TimeoutError("timed out"), "can't reach"),
    (socket.timeout("timed out"), "can't reach"),
    (ConnectionError("HTTP 429: rate_limit_error"), "busy"),
    (ConnectionError("HTTP 500: api_error"), "problems"),
    (ConnectionError("HTTP 503: overloaded"), "problems"),
    (ConnectionError("HTTP 529: overloaded_error"), "problems"),
    (ConnectionError("HTTP 401: invalid x-api-key sk-ant-api03-" + "SECRET" * 8), "API key"),
    (RuntimeError("something unexpected"), "couldn't get an answer"),
])
def test_provider_failure_becomes_a_clear_reply(ex, caplog, err, expect):
    ex._ai_client.make_tool_request.side_effect = err
    resp = ex._process_sync("open my notes please")
    assert resp.success is False and resp.error.startswith("ai_request_failed")
    assert expect in resp.content
    assert "SECRET" not in resp.content and "SECRET" not in caplog.text  # never echo provider text/keys
    assert get_hud_status()["phase"] == "idle"  # not stuck in thinking / executing_tool
    assert roles(ex) == ["user", "assistant"]  # the user message got an answer
    ex._ai_client.make_tool_request.side_effect = None  # provider is back: the next turn works normally
    ex._ai_client.make_tool_request.return_value = text("all good")
    ok = ex._process_sync("try again")
    assert ok.success and ok.content == "all good" and roles(ex) == ["user", "assistant"] * 2


def test_arabic_user_gets_an_arabic_error(ex):
    ex._ai_client.make_tool_request.side_effect = ConnectionError("Connection error: down")
    resp = ex._process_sync("افتح الملاحظات")
    assert any("؀" <= c <= "ۿ" for c in resp.content)


def test_async_process_resolves_without_exception_and_frees_the_lock(ex):
    ex._ai_client.make_tool_request.side_effect = ConnectionError("HTTP 503: x")
    errors = []
    fut = ex.process("hello", on_error=errors.append, origin="telegram")
    resp = fut.result(timeout=10)
    assert resp.success is False and errors == []  # on_error is for crashes; this is a handled outage
    got = []

    def take_lock():
        got.append(ex._run_lock.acquire(blocking=False))
        if got[-1]:
            ex._run_lock.release()
    t = threading.Thread(target=take_lock)
    t.start()
    t.join(5)
    assert got == [True]  # another thread can take the turn lock
    assert ex.state.value == "idle"


def test_failure_after_a_tool_ran_reports_what_was_done(ex):
    ex._ai_client.make_tool_request.side_effect = [tool_use("app_close", {"app_name": "x"}),
                                                   ConnectionError("Connection error: dropped")]
    resp = ex._process_sync("close x then tell me")
    assert resp.success is False and resp.tools_used == ["app_close"]
    assert "app_close ok" in resp.content and "can't reach" in resp.content
    assert ex.ran == [{"app_name": "x"}] and get_hud_status()["phase"] == "idle"


@pytest.mark.parametrize("request_text,says", [("keep closing x", "limit of 3 steps"), ("أغلق كل شيء", "لعدد الخطوات (3)")])
def test_step_limit_is_reported_as_unfinished(ex, request_text, says):
    ex._max_iterations = 3
    ex._ai_client.make_tool_request.return_value = tool_use("app_close", {"app_name": "x"})
    resp = ex._process_sync(request_text)
    assert resp.success is False and resp.error == "step_limit" and len(ex.ran) == 3
    assert says in resp.content and "✅" not in resp.content and resp.content.count("app_close ok") == 1
    assert get_hud_status()["phase"] == "idle" and roles(ex) == ["user", "assistant"]


def test_answer_on_the_last_allowed_step_is_a_normal_reply(ex):
    ex._max_iterations = 2
    ex._ai_client.make_tool_request.side_effect = [tool_use("app_close", {"app_name": "x"}), text("Closed x.")]
    resp = ex._process_sync("close x then tell me")
    assert resp.success and resp.content == "Closed x."


def test_cancelled_turn_is_not_reported_as_done(ex):
    def cancel_then_reply(*a, **k):
        ex._cancel_flag = True
        return text("partial")
    ex._ai_client.make_tool_request.side_effect = cancel_then_reply
    resp = ex._process_sync("write a long story")
    assert resp.success is False and resp.error == "cancelled" and "✅" not in resp.content


@pytest.mark.parametrize("bad", [
    None, [], "oops", 42, {"content": "just text"}, {"content": [1, 2]}, {"content": None, "x": 1},
    {}, {"content": []}, {"content": [{"type": "text", "text": ""}]},
])
def test_malformed_or_empty_model_replies_never_crash_or_claim_success(ex, bad):
    ex._ai_client.make_tool_request.return_value = bad
    resp = ex._process_sync("do something")
    assert resp.success is False and "empty or unreadable" in resp.content
    assert "completed" not in resp.content.lower()  # no fake "I've completed the requested actions"
    assert get_hud_status()["phase"] == "idle" and roles(ex) == ["user", "assistant"]


def test_tool_input_that_is_not_an_object_runs_with_empty_args(ex):
    ex._ai_client.make_tool_request.side_effect = [tool_use("app_close", "not-a-dict"), text("done")]
    resp = ex._process_sync("close it")
    assert resp.success and ex.ran == [{}]


def test_a_crashing_tool_fails_its_step_not_the_turn(ex):
    ex._ai_client.make_tool_request.side_effect = [tool_use("media_control"), text("The media tool failed.")]
    resp = ex._process_sync("please run my special gadget")
    assert resp.success and "failed" in resp.content
    assert ex._turn_outcomes == [("media_control", False)] and get_hud_status()["phase"] == "idle"


def test_user_cancel_is_not_reported_as_an_outage(ex):
    def cancelled(*a, **k):
        ex._cancel_flag = True
        raise RuntimeError("Request cancelled")
    ex._ai_client.make_tool_request.side_effect = cancelled
    with pytest.raises(RuntimeError, match="cancelled"):
        ex._process_sync("think carefully about my request")


def test_describe_provider_error_is_user_safe():
    assert "empty or unreadable" in describe_provider_error(MalformedModelResponse("x"))
    for msg in ("HTTP 400: bad request sk-ant-api03-abc", "Connection error: https://api.anthropic.com/v1"):
        text_ = describe_provider_error(ConnectionError(msg))
        assert "sk-ant" not in text_ and "http" not in text_.lower()


# --- AIClient / ModelRouter: retry policy over the (faked) wire ------------------------

class _NoSleep:
    sleep = staticmethod(lambda s: None)

    def __getattr__(self, name):
        return getattr(time, name)


class FakeWire:
    """urlopen stand-in: raises the scripted errors in order, then answers 200 with ``body``."""

    def __init__(self, script, body=b'{"content": [{"type": "text", "text": "ok"}]}'):
        self.script, self.body, self.calls = list(script), body, 0

    def __call__(self, req, timeout=0):
        self.calls += 1
        if self.script:
            raise self.script.pop(0)
        resp = MagicMock()
        resp.__enter__.return_value.read.return_value = self.body
        return resp


def http(code):
    return urllib.error.HTTPError("https://api.anthropic.com/v1/messages", code, "err", {}, None)


PAYLOAD = {"system": "s", "messages": [{"role": "user", "content": "hi"}], "tools": []}


@pytest.fixture
def wire(monkeypatch):
    monkeypatch.setattr(ai_mod, "time", _NoSleep())

    def install(*script, **kw):
        w = FakeWire(script, **kw)
        monkeypatch.setattr(ai_mod.urllib.request, "urlopen", w)
        return w
    return install


@pytest.mark.parametrize("code", RETRYABLE_HTTP)
def test_transient_http_status_is_retried_then_succeeds(wire, code):
    w = wire(http(code), http(code))
    out = AIClient(api_key="k").make_tool_request(PAYLOAD, max_attempts=3, backoff=0)
    assert out["content"][0]["text"] == "ok" and w.calls == 3


def test_expected_retry_statuses():
    assert {429, 500, 502, 503, 504, 529} == set(RETRYABLE_HTTP)


def test_client_error_is_not_retried(wire):
    w = wire(http(400), http(400))
    with pytest.raises(ConnectionError, match="HTTP 400"):
        AIClient(api_key="k").make_tool_request(PAYLOAD, max_attempts=3, backoff=0)
    assert w.calls == 1


def test_exhausted_429_raises_a_classifiable_error(wire):
    w = wire(http(429), http(429), http(429))
    client = AIClient(api_key="k")
    with pytest.raises(ConnectionError, match="HTTP 429") as info:
        client.make_tool_request(PAYLOAD, max_attempts=3, backoff=0)
    assert w.calls == 3 and "busy" in describe_provider_error(info.value)


def test_network_down_is_retried_and_reported(wire):
    w = wire(*[urllib.error.URLError("network is unreachable")] * 3)
    with pytest.raises(ConnectionError, match="Connection error"):
        AIClient(api_key="k").make_tool_request(PAYLOAD, max_attempts=3, backoff=0)
    assert w.calls == 3


def test_garbage_body_surfaces_as_error_not_crash(wire):
    wire(body=b"<html>502 Bad Gateway</html>")
    with pytest.raises(Exception):  # JSON decode error: the executor turns it into a reply (next test)
        AIClient(api_key="k").make_tool_request(PAYLOAD, max_attempts=1, backoff=0)


def test_full_stack_outage_through_router_and_executor(wire, tmp_path):
    wire(*[http(503)] * 3)
    router = ModelRouter(AIClient(api_key="k"), provider="anthropic")
    e = AgentExecutor(ai_client=router, database=None, approvals=ApprovalManager(dispatch=lambda fn: fn()),
                      memory=ConversationMemory(memory_file=tmp_path / "memory.json"))
    resp = e._process_sync("hello there")
    assert resp.success is False and "problems" in resp.content and get_hud_status()["phase"] == "idle"
    wire(body=b"<html>not json</html>")
    resp = e._process_sync("hello again")
    assert resp.success is False and "empty or unreadable" not in resp.content  # a transport/parse failure
    assert get_hud_status()["phase"] == "idle" and roles(e) == ["user", "assistant"] * 2
