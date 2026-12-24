"""Multi-provider config, OpenAI-compatible translation, loopback guard, Anthropic caching intact."""
import io
import json
import urllib.error
import urllib.parse
from unittest.mock import MagicMock

import pytest

import ui_server
from src.config import settings as S
from src.services import openai_compat as oc
from src.services.ai_client import AIClient
from src.services.model_router import ModelRouter, Route

PORT = 5000
BASE = f"http://127.0.0.1:{PORT}"
ENV_KEYS = [n for e in S.PROVIDER_ENV.values() for n in (*e["key"], *e["model"], e["url"] or "AI_PROVIDER")] + ["AI_PROVIDER"]


@pytest.fixture
def env(tmp_path, monkeypatch):
    f = tmp_path / ".env"
    monkeypatch.setattr(S, "resolve_env_path", lambda *a, **k: f)
    for k in ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    S.invalidate_config_cache()
    yield f
    for k in ENV_KEYS:  # save_ai_config writes os.environ directly
        monkeypatch.delenv(k, raising=False)
    S.invalidate_config_cache()


# ---- persistence / key isolation ------------------------------------------

def test_keys_models_urls_are_isolated_per_provider(env):
    S.save_ai_config("claude-x", "sk-ant-AAAA1111", "English", provider="anthropic")
    S.save_ai_config("gpt-4o", "sk-openai-BBBB2222", "English", provider="openai")
    S.save_ai_config("llama3", "", "English", provider="ollama", base_url="http://localhost:11434")
    S.save_ai_config("m1", "sk-custom-CCCC3333", "English", provider="custom", base_url="https://api.groq.com/openai/v1")
    S.save_ai_config("gemini-2.5-pro", "AIza-DDDD4444", "English", provider="gemini")
    S.save_ai_config("gpt-4o-mini", "", "English", provider="openai")  # blank key keeps the old one
    text = env.read_text(encoding="utf-8")
    assert "AI_PROVIDER=openai" in text
    for secret in ("sk-ant-AAAA1111", "sk-openai-BBBB2222", "sk-custom-CCCC3333", "AIza-DDDD4444"):
        assert secret in text
    cfg = S.Settings().get_config_dict()
    p = cfg["providers"]
    assert cfg["provider"] == "openai" and cfg["model"] == "gpt-4o-mini" and cfg["has_api_key"]
    assert p["anthropic"]["model"] == "claude-x" and p["gemini"]["model"] == "gemini-2.5-pro"
    assert p["ollama"]["base_url"] == "http://localhost:11434" and not p["ollama"]["has_api_key"]
    assert p["custom"]["base_url"] == "https://api.groq.com/openai/v1"
    assert all(p[x]["has_api_key"] for x in ("anthropic", "openai", "gemini", "custom"))
    assert "sk-openai-BBBB2222" not in json.dumps(cfg)  # masked


def test_legacy_save_keeps_provider_and_edits_anthropic(env):
    S.save_ai_config("m", "sk-o", provider="openai")
    S.save_ai_config("claude-y", "sk-ant-1234567890", "English")
    assert S.get_active_provider() == "openai"
    assert S.get_provider_config("anthropic")["model"] == "claude-y"


def test_unknown_provider_and_newline_rejected(env):
    with pytest.raises(ValueError):
        S.save_ai_config("m", "", provider="evil")
    with pytest.raises(ValueError):
        S.save_ai_config("m", "", provider="custom", base_url="https://x\nAI_API_KEY=1")


# ---- HUD endpoints ----------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(ui_server, "_HUD_PORT", PORT)
    saved = MagicMock()
    monkeypatch.setattr(ui_server, "save_ai_config", saved)
    c = ui_server.flask_app.test_client()
    c.saved = saved
    return c


def _post(client, path, **body):
    return client.post(path, base_url=BASE, headers={"X-HUD-Token": ui_server._HUD_TOKEN}, json=body)


def test_config_post_passes_provider_and_base_url(client):
    r = _post(client, "/config", provider="custom", model="m", base_url="https://openrouter.ai/api/v1", api_key="k")
    assert r.status_code == 200
    kw = client.saved.call_args.kwargs
    assert (kw["provider"], kw["base_url"]) == ("custom", "https://openrouter.ai/api/v1")


@pytest.mark.parametrize("provider,url", [
    ("ollama", "http://evil.example:11434"), ("ollama", "http://127.0.0.1.evil.com"), ("ollama", "file:///etc/passwd"),
    ("custom", "http://evil.example/v1"), ("custom", "ftp://x.com"), ("custom", ""),
])
@pytest.mark.parametrize("path", ["/config", "/test_config"])
def test_bad_base_urls_rejected(client, path, provider, url):
    r = _post(client, path, provider=provider, model="m", base_url=url)
    assert r.status_code == 400
    client.saved.assert_not_called()


def test_loopback_http_allowed_for_custom_and_ollama(client):
    assert _post(client, "/config", provider="custom", model="m", base_url="http://127.0.0.1:8080/v1").status_code == 200
    assert _post(client, "/config", provider="ollama", model="m", base_url="http://localhost:11434").status_code == 200


def test_test_config_uses_selected_providers_stored_key(client, env, monkeypatch):
    S.save_ai_config("gpt-4o-mini", "sk-openai-REAL", provider="openai")
    made = {}

    class Fake(oc.OpenAICompatClient):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            made.update(provider=self.provider, key=self._api_key, model=self._model)

        def test_connection(self):
            return True, "ok"

    monkeypatch.setattr(ui_server, "OpenAICompatClient", Fake)
    r = _post(client, "/test_config", provider="openai", model="", api_key="")
    assert r.get_json()["ok"] and made == {"provider": "openai", "key": "sk-openai-REAL", "model": "gpt-4o-mini"}


# ---- translation ------------------------------------------------------------

PAYLOAD = {
    "model": "claude", "max_tokens": 100,
    "system": [{"type": "text", "text": "be brief", "cache_control": {"type": "ephemeral"}}],
    "tools": [{"name": "open_app", "description": "d", "input_schema": {"type": "object", "properties": {"n": {"type": "string"}}}}],
    "messages": [
        {"role": "user", "content": "open notepad"},
        {"role": "assistant", "content": [{"type": "text", "text": "ok"},
                                          {"type": "tool_use", "id": "t1", "name": "open_app", "input": {"n": "notepad"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "opened"},
                                     {"type": "text", "text": "thanks"}]},
    ],
}


def test_request_translation():
    b = oc.to_openai_request(PAYLOAD, "gpt-4o-mini", stream=True)
    assert b["model"] == "gpt-4o-mini" and b["stream"] and b["max_tokens"] == 100
    assert "cache_control" not in json.dumps(b)
    assert b["tools"][0] == {"type": "function", "function": {"name": "open_app", "description": "d",
                                                              "parameters": PAYLOAD["tools"][0]["input_schema"]}}
    roles = [m["role"] for m in b["messages"]]
    assert roles == ["system", "user", "assistant", "tool", "user"]
    assert b["messages"][2]["tool_calls"][0]["function"] == {"name": "open_app", "arguments": '{"n": "notepad"}'}
    assert b["messages"][3] == {"role": "tool", "tool_call_id": "t1", "content": "opened"}


def test_response_translation_with_tool_call():
    r = oc.from_openai_response({"choices": [{"finish_reason": "tool_calls", "message": {
        "content": "sure", "tool_calls": [{"id": "c1", "function": {"name": "open_app", "arguments": '{"n": "x"}'}}]}}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 4}}, "m")
    assert r["stop_reason"] == "tool_use" and r["usage"] == {"input_tokens": 3, "output_tokens": 4}
    assert r["content"] == [{"type": "text", "text": "sure"},
                            {"type": "tool_use", "id": "c1", "name": "open_app", "input": {"n": "x"}}]


def test_stream_assembles_text_and_split_tool_call():
    lines = [f"data: {json.dumps(c)}" for c in (
        {"choices": [{"delta": {"content": "Hel"}}]},
        {"choices": [{"delta": {"content": "lo"}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "open_app", "arguments": '{"n"'}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": ': "x"}'}}]}, "finish_reason": "tool_calls"}]},
    )] + ["data: [DONE]"]
    got = []
    r = oc.parse_openai_stream(lines, "m", got.append)
    assert got == ["Hel", "lo"] and r["stop_reason"] == "tool_use"
    assert r["content"][1] == {"type": "tool_use", "id": "c1", "name": "open_app", "input": {"n": "x"}}


def test_stream_parallel_indexless_tool_calls():
    tc = lambda i, n, a: {"choices": [{"delta": {"tool_calls": [{"id": i, "function": {"name": n, "arguments": a}}]}}]}
    lines = [f"data: {json.dumps(c)}" for c in (tc("a", "open_app", "{}"), tc("b", "file_list", "{}"))]
    r = oc.parse_openai_stream(lines, "m")
    assert [b["name"] for b in r["content"]] == ["open_app", "file_list"]


def test_custom_provider_requires_model(client):
    r = _post(client, "/config", provider="custom", model=" ", base_url="https://x.example/v1")
    assert r.status_code == 400


def test_redirect_is_blocked_not_followed(monkeypatch):
    import http.client
    import urllib.request

    class Conn:  # fake HTTP connection answering 302 to another host
        def __init__(self, *a, **k): pass
        sock = None
        def set_debuglevel(self, *a): pass
        def request(self, *a, **k): pass
        def getresponse(self):
            r = http.client.HTTPResponse(MagicMock())
            r.fp = io.BytesIO(b"HTTP/1.1 302 Found\r\nLocation: https://evil.example/\r\n\r\n")
            r.begin()
            return r
        def close(self): pass
    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", lambda self, req: self.do_open(Conn, req))
    with pytest.raises(ConnectionError) as e:
        oc.OpenAICompatClient("openai", "", "sk-k", "m").make_tool_request(PAYLOAD, max_attempts=1)
    assert "302" in str(e.value)


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.mark.parametrize("provider,base,expect_url,key", [
    ("openai", "", "https://api.openai.com/v1/chat/completions", "sk-o"),
    ("gemini", "", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "AIza"),
    ("custom", "https://api.groq.com/openai/v1/", "https://api.groq.com/openai/v1/chat/completions", "gk"),
    ("ollama", "http://127.0.0.1:11434", "http://127.0.0.1:11434/v1/chat/completions", ""),
])
def test_client_hits_right_endpoint_with_bearer(monkeypatch, provider, base, expect_url, key):
    seen = {}

    def fake_open(self, req, timeout=None):
        seen.update(url=req.full_url, auth=req.get_header("Authorization"), body=json.loads(req.data))
        return _Resp(json.dumps({"choices": [{"message": {"content": "hi"}}]}).encode())

    monkeypatch.setattr("urllib.request.OpenerDirector.open", fake_open)
    r = oc.OpenAICompatClient(provider, base, key, "mdl").make_tool_request(PAYLOAD)
    assert r["content"][0]["text"] == "hi" and seen["url"] == expect_url
    assert seen["auth"] == (f"Bearer {key}" if key else None) and seen["body"]["model"] == "mdl"


@pytest.mark.parametrize("provider,url", [("ollama", "http://evil.example:11434"), ("custom", "http://evil.example/v1")])
def test_client_refuses_bad_urls_without_network(monkeypatch, provider, url):
    monkeypatch.setattr("urllib.request.OpenerDirector.open", lambda *a, **k: pytest.fail("network call"))
    with pytest.raises(ValueError):
        oc.OpenAICompatClient(provider, url, "k", "m").make_tool_request(PAYLOAD)


def test_http_error_redacts_key(monkeypatch):
    import urllib.error

    def boom(self, req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 401, "x", {}, io.BytesIO(b'bad key sk-secret-1'))

    monkeypatch.setattr("urllib.request.OpenerDirector.open", boom)
    with pytest.raises(ConnectionError) as e:
        oc.OpenAICompatClient("openai", "", "sk-secret-1", "m").make_tool_request(PAYLOAD, max_attempts=1)
    assert "sk-secret-1" not in str(e.value) and "401" in str(e.value)


# ---- router -----------------------------------------------------------------

ANTH = {"content": [{"type": "text", "text": "a"}], "stop_reason": "end_turn", "usage": {}}


def test_router_defaults_to_anthropic_with_payload_untouched(env):
    a = MagicMock()
    a.make_tool_request.return_value = ANTH
    a.stream_tool_request.return_value = ANTH
    r = ModelRouter(a)
    assert r.make_tool_request(PAYLOAD) == ANTH and a.make_tool_request.call_args.args[0] is PAYLOAD
    r.stream_tool_request(PAYLOAD, on_text=print)
    assert a.stream_tool_request.call_args.args[0] is PAYLOAD  # AIClient still applies caching itself


def test_router_switches_provider_live(env, monkeypatch):
    a = MagicMock()
    r = ModelRouter(a)
    S.save_ai_config("gpt-4o-mini", "sk-o", provider="openai")
    r.configure()
    assert r.provider == "openai"
    monkeypatch.setattr("urllib.request.OpenerDirector.open",
                        lambda self, req, timeout=None: _Resp(json.dumps({"choices": [{"message": {"content": "gpt"}}]}).encode()))
    assert r.make_tool_request(PAYLOAD)["content"][0]["text"] == "gpt"
    a.make_tool_request.assert_not_called()
    r.configure("anthropic")
    r.make_tool_request(PAYLOAD)
    a.make_tool_request.assert_called_once()


def test_anthropic_prompt_caching_intact():
    from src.services.ai_client import apply_prompt_caching
    out = apply_prompt_caching(json.loads(json.dumps(PAYLOAD)))
    assert "cache_control" in json.dumps(out)


# ---- router: task-aware selection --------------------------------------------

CLOUD = {"AI_API_KEY": "sk-ant-1", "AI_MODEL": "claude-sonnet-t", "AI_FAST_MODEL": "claude-haiku-t"}
ROUTED = {**CLOUD, "ALTRON_AUTO_ROUTE": "true"}


@pytest.fixture
def router(env, monkeypatch, tmp_path):
    """Build a router over a real AIClient from the given .env values."""
    monkeypatch.setenv("ALTRON_DATA_DIR", str(tmp_path))
    for k in ("ALTRON_AUTO_ROUTE", "AI_FAST_MODEL", "AI_FALLBACK_PROVIDER", "ALTRON_DAILY_BUDGET_USD"):
        monkeypatch.delenv(k, raising=False)

    def build(**values):
        env.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
        S.invalidate_config_cache()
        c = S.get_provider_config("anthropic")
        return ModelRouter(AIClient(api_key=c["api_key"], model=c["model"]))
    return build


@pytest.mark.parametrize("message,signals,task,model", [
    ("pause", {"local_intent_hit": True}, "local", "local"),
    ("tell me a joke", {}, "chat", "claude-haiku-t"),
    ("fix my script", {"active_packs": ("dev_coding",)}, "coding", "claude-sonnet-t"),
    ("compare these two laptops", {}, "research", "claude-sonnet-t"),
    ("sum up https://example.com", {}, "research", "claude-sonnet-t"),
    ("analyze my spending", {}, "analysis", "claude-sonnet-t"),
    ("حلل هذا التقرير", {}, "analysis", "claude-sonnet-t"),
    ("do a then b", {"compound": True}, "analysis", "claude-sonnet-t"),
    ("go on", {"history_depth": 9999}, "analysis", "claude-sonnet-t"),
    ("pause", {"local_intent_hit": True, "tainted_resume": True}, "analysis", "claude-sonnet-t"),  # never downgraded
])
def test_route_picks_task_and_model(router, message, signals, task, model):
    r = router(**ROUTED).route(message, **signals)
    assert (r.task, r.model) == (task, model)
    assert r.provider == ("local" if task == "local" else "anthropic")


def test_route_keeps_the_configured_model_when_auto_route_is_off(router):
    r = router(**CLOUD)
    assert {r.route(m).model for m in ("tell me a joke", "compare these two laptops")} == {"claude-sonnet-t"}


def _pin(r, model):
    r.update_config(model=model)  # what the set_active_model tool does to the client it was given: the router
    r.manual_model = r.model


def test_route_respects_a_manual_model_until_the_next_config_save(router):
    r = router(**ROUTED)
    _pin(r, "claude-pinned")
    assert r.route("tell me a joke").model == "claude-pinned"
    r._anthropic.update_config(model="claude-sonnet-t")  # main.py saves on the inner client
    assert r.manual_model is None and r.route("tell me a joke").model == "claude-haiku-t"


def test_route_keeps_the_active_model_of_other_providers(router):
    r = router(**ROUTED, AI_PROVIDER="ollama", OLLAMA_MODEL="llama-t").route("tell me a joke")
    assert (r.task, r.provider, r.model) == ("chat", "ollama", "llama-t")


# ---- router: fallback on provider failure --------------------------------------

def _http(code):
    return lambda: urllib.error.HTTPError("https://x", code, "err", {}, io.BytesIO(b"provider text"))


def _down():
    return urllib.error.URLError("network is unreachable")


class _Wire:
    """Network for both clients. ``fail[model]`` builds the error to raise; ``sent`` lists (host, model, key)."""
    def __init__(self):
        self.fail, self.sent, self.stream = {}, [], {}

    def __call__(self, req, timeout=None):
        body = json.loads(req.data)
        self.sent.append((urllib.parse.urlparse(req.full_url).hostname, body["model"],
                          req.get_header("X-api-key") or req.get_header("Authorization")))
        if body["model"] in self.fail:
            raise self.fail[body["model"]]()
        if body.get("stream"):
            return _Lines(self.stream.get(body["model"], [_sse_text(body["model"])]))
        text = body["model"]
        if "anthropic" in req.full_url:
            return _Resp(json.dumps({"content": [{"type": "text", "text": text}]}).encode())
        return _Resp(json.dumps({"choices": [{"message": {"content": text}}]}).encode())

    @property
    def models(self):
        return [m for _, m, _ in self.sent]


class _Lines(list):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _sse_text(text):
    return b"data: " + json.dumps({"type": "content_block_delta", "index": 0,
                                   "delta": {"type": "text_delta", "text": text}}).encode()


SSE_OVERLOADED = b'data: {"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}'


@pytest.fixture
def wire(monkeypatch):
    w = _Wire()
    monkeypatch.setattr("urllib.request.urlopen", w)
    monkeypatch.setattr("urllib.request.OpenerDirector.open", lambda self, req, timeout=None: w(req, timeout))
    return w


def _ask(r, model="claude-sonnet-t"):
    out = r.make_tool_request({**PAYLOAD, "model": model}, max_attempts=1, backoff=0)
    return out["content"][0]["text"]


def _overspend():
    from src.services import usage_tracker
    usage_tracker.record("claude-sonnet-t", {"input_tokens": 50_000_000})


def test_no_fallback_by_default(router, wire):
    wire.fail["claude-sonnet-t"] = _http(529)
    with pytest.raises(ConnectionError, match="529"):
        _ask(router(**CLOUD, OPENAI_API_KEY="sk-o"))  # a saved key alone is not consent to use that provider
    assert wire.models == ["claude-sonnet-t"]


@pytest.mark.parametrize("failing,other", [("claude-sonnet-t", "claude-haiku-t"), ("claude-haiku-t", "claude-sonnet-t")])
def test_auto_route_falls_back_to_the_other_claude_model(router, wire, failing, other):
    wire.fail[failing] = _http(529)
    assert _ask(router(**ROUTED), failing) == other
    assert wire.models == [failing, other]


def test_manual_model_is_never_swapped(router, wire):
    r = router(**ROUTED)
    _pin(r, "claude-sonnet-t")
    wire.fail["claude-sonnet-t"] = _http(529)
    with pytest.raises(ConnectionError):
        _ask(r)
    assert wire.models == ["claude-sonnet-t"]


@pytest.mark.parametrize("code", [400, 401])
def test_bad_request_or_key_never_falls_back(router, wire, code):
    wire.fail["claude-sonnet-t"] = _http(code)
    with pytest.raises(ConnectionError, match=str(code)):
        _ask(router(**ROUTED, AI_FALLBACK_PROVIDER="openai", OPENAI_API_KEY="sk-o"))
    assert len(wire.sent) == 1


def test_named_provider_takes_over_with_its_own_key_then_primary_is_tried_again(router, wire):
    r = router(**CLOUD, AI_FALLBACK_PROVIDER="openai", OPENAI_API_KEY="sk-o", OPENAI_MODEL="gpt-t")
    wire.fail["claude-sonnet-t"] = _down
    assert _ask(r) == "gpt-t"
    assert wire.sent == [("api.anthropic.com", "claude-sonnet-t", "sk-ant-1"), ("api.openai.com", "gpt-t", "Bearer sk-o")]
    wire.fail.clear()
    assert _ask(r) == "claude-sonnet-t" and r.provider == "anthropic"


def test_same_provider_is_tried_before_another_company(router, wire):
    r = router(**ROUTED, AI_FALLBACK_PROVIDER="openai", OPENAI_API_KEY="sk-o", OPENAI_MODEL="gpt-t")
    wire.fail.update({"claude-sonnet-t": _http(503), "claude-haiku-t": _http(503)})
    assert _ask(r) == "gpt-t" and wire.models == ["claude-sonnet-t", "claude-haiku-t", "gpt-t"]


def test_fallback_to_anthropic_sends_a_claude_model(router, wire):
    r = router(**CLOUD, AI_PROVIDER="openai", OPENAI_API_KEY="sk-o", OPENAI_MODEL="gpt-t", AI_FALLBACK_PROVIDER="anthropic")
    wire.fail["gpt-t"] = _http(500)
    assert _ask(r, "gpt-t") == "claude-sonnet-t"


@pytest.mark.parametrize("local", [
    {"AI_PROVIDER": "ollama", "OLLAMA_MODEL": "llama-t"},
    {"AI_PROVIDER": "custom", "CUSTOM_MODEL": "llama-t", "CUSTOM_BASE_URL": "http://127.0.0.1:1234/v1"},
])
def test_local_conversation_never_falls_back_to_the_cloud(router, wire, local):
    r = router(**CLOUD, **local, AI_FALLBACK_PROVIDER="anthropic")
    wire.fail["llama-t"] = _down
    with pytest.raises(ConnectionError):
        _ask(r, "llama-t")
    assert [h for h, _, _ in wire.sent] == ["127.0.0.1"]


@pytest.mark.parametrize("extra", [{"AI_FALLBACK_PROVIDER": "openai"}, {"AI_FALLBACK_PROVIDER": "nope"},
                                   {"AI_FALLBACK_PROVIDER": "custom", "CUSTOM_BASE_URL": "https://x.example"}])
def test_unusable_fallback_provider_is_ignored(router, wire, extra):
    wire.fail["claude-sonnet-t"] = _down
    with pytest.raises(ConnectionError):
        _ask(router(**CLOUD, **extra))
    assert len(wire.sent) == 1


@pytest.mark.parametrize("cap", ["1", "one dollar"])  # over the cap, or a cap that cannot be read
def test_over_budget_allows_only_a_local_fallback(router, wire, cap):
    from src.services.usage_tracker import BudgetError
    over = {**ROUTED, "ALTRON_DAILY_BUDGET_USD": cap}
    r = router(**over, AI_FALLBACK_PROVIDER="openai", OPENAI_API_KEY="sk-o", OPENAI_MODEL="gpt-t")
    _overspend()
    with pytest.raises(BudgetError):
        _ask(r)
    assert not wire.sent  # no paid model at all, not even the cheaper one
    assert _ask(router(**over, AI_FALLBACK_PROVIDER="ollama", OLLAMA_MODEL="llama-t")) == "llama-t"
    assert wire.models == ["llama-t"]


def test_when_every_fallback_fails_the_first_error_is_raised(router, wire, caplog):
    r = router(**CLOUD, AI_FALLBACK_PROVIDER="openai", OPENAI_API_KEY="sk-o", OPENAI_MODEL="gpt-t")
    wire.fail.update({"claude-sonnet-t": _http(529), "gpt-t": _http(401)})
    with pytest.raises(ConnectionError, match="529"):
        _ask(r)
    assert "provider text" not in caplog.text


def test_cancel_stops_before_the_fallback(router, wire):
    r = router(**ROUTED)

    def fail_after_cancel():
        r.cancel()
        return _http(529)()
    wire.fail["claude-sonnet-t"] = fail_after_cancel
    with pytest.raises(ConnectionError):
        _ask(r)
    assert wire.models == ["claude-sonnet-t"]


@pytest.mark.parametrize("lines,spoken,models", [
    ([SSE_OVERLOADED], ["claude-haiku-t"], ["claude-sonnet-t", "claude-haiku-t"]),
    ([_sse_text("Hel"), SSE_OVERLOADED], ["Hel"], ["claude-sonnet-t"]),  # already spoken: never answered twice
])
def test_stream_falls_back_only_before_any_text(router, wire, lines, spoken, models):
    r, heard = router(**ROUTED), []
    wire.stream["claude-sonnet-t"] = lines
    try:
        r.stream_tool_request({**PAYLOAD, "model": "claude-sonnet-t"}, on_text=heard.append, max_attempts=1, backoff=0)
    except ConnectionError:
        assert len(models) == 1
    assert heard == spoken and wire.models == models


# ---- router: wired into the executor --------------------------------------------

@pytest.fixture
def agent(router, tmp_path, monkeypatch):
    """An executor over a real router built from the given .env values."""
    from src.agent.executor import AgentExecutor
    from src.agent.memory import ConversationMemory
    monkeypatch.setattr("time.sleep", lambda s: None)  # no waiting between retries

    def build(**values):
        return AgentExecutor(ai_client=router(**values), database=None,
                             memory=ConversationMemory(memory_file=tmp_path / "m.json"))
    return build


def _turn(ex, wire, text):
    """Run one turn; returns (response, models contacted in order, retries collapsed)."""
    wire.sent.clear()
    resp = ex._process_sync(text)
    return resp, list(dict.fromkeys(wire.models))


def test_executor_uses_the_level_and_model_from_route(agent, wire, monkeypatch):
    ex = agent(**ROUTED)
    monkeypatch.setattr(ModelRouter, "route", lambda self, message, **signals: Route(
        task="coding", provider="anthropic", model="claude-routed", reason="code_pack", level="L3"))
    assert _turn(ex, wire, "tell me a joke")[1] == ["claude-routed"] and ex._turn_level == "L3"


def test_executor_turn_survives_an_overloaded_model(agent, wire):
    wire.fail["claude-haiku-t"] = _http(529)
    resp, models = _turn(agent(**ROUTED), wire, "tell me a joke")
    assert resp.success and models == ["claude-haiku-t", "claude-sonnet-t"]


def test_executor_over_budget_uses_the_local_backup_or_says_why(agent, wire):
    over = {**ROUTED, "ALTRON_DAILY_BUDGET_USD": "1"}
    ex = agent(**over)
    _overspend()
    resp, models = _turn(ex, wire, "tell me a joke")
    assert not resp.success and models == [] and "spending limit" in resp.content
    resp, models = _turn(agent(**over, AI_FALLBACK_PROVIDER="ollama", OLLAMA_MODEL="llama-t"), wire, "tell me a joke")
    assert resp.success and models == ["llama-t"]


def test_executor_never_sends_a_local_turn_to_the_cloud(agent, wire):
    ex = agent(**ROUTED, AI_PROVIDER="ollama", OLLAMA_MODEL="llama-t", AI_FALLBACK_PROVIDER="anthropic")
    wire.fail["llama-t"] = _down
    resp, _ = _turn(ex, wire, "compare these two laptops")
    assert not resp.success and {host for host, _, _ in wire.sent} == {"127.0.0.1"}


def test_executor_cancel_stops_retries_and_fallback(agent, wire):
    ex = agent(**ROUTED, AI_FALLBACK_PROVIDER="openai", OPENAI_API_KEY="sk-o", OPENAI_MODEL="gpt-t")

    def fail_after_cancel():
        ex.cancel()
        return _http(529)()
    wire.fail["claude-haiku-t"] = fail_after_cancel
    with pytest.raises(ConnectionError):
        ex._process_sync("tell me a joke")
    assert wire.models == ["claude-haiku-t"]


def test_executor_pinned_model_is_kept_until_the_next_config_save(agent, wire):
    ex = agent(**ROUTED)
    assert ex.registry.execute("set_active_model", model_name="haiku").success
    wire.fail["claude-haiku-t"] = _http(529)
    resp, models = _turn(ex, wire, "compare these two laptops")
    assert not resp.success and models == ["claude-haiku-t"]  # neither routed nor swapped
    ex._ai_client._anthropic.update_config(model="claude-sonnet-t")  # main.py saves on the inner client
    assert _turn(ex, wire, "compare these two laptops")[1] == ["claude-sonnet-t"]
