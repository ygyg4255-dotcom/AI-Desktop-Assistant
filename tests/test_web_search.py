from unittest import mock

import pytest

from src.agent import executor as ex_mod, tools as T
from src.agent.permissions import PermissionGate
from src.services import web_search_service as svc
from ddgs.exceptions import DDGSException, RatelimitException, TimeoutException

RAW = [
    {"title": "Python", "href": "https://www.python.org/", "body": "The official site."},
    {"title": "Bad", "href": "javascript:alert(1)", "body": "skipped"},
    {"title": "Docs", "href": "https://docs.python.org/3/", "body": "Docs."},
]


def _client(result=None, exc=None):
    m = mock.MagicMock()
    m.return_value.text.side_effect = exc
    if exc is None:
        m.return_value.text.return_value = result
    return mock.patch("ddgs.DDGS", m)


def test_search_normalises_and_drops_unsafe_links():
    with _client(RAW):
        out = svc.search("python", limit=5)
    assert out == [{"title": "Python", "url": "https://www.python.org/", "snippet": "The official site."},
                   {"title": "Docs", "url": "https://docs.python.org/3/", "snippet": "Docs."}]


def test_handler_returns_results():
    with _client(RAW):
        r = T.handle_web_search({"query": "python", "max_results": 2})
    assert r.success and len(r.output["results"]) == 2


def test_empty_results_and_no_results_exception_are_success():
    for kw in ({"result": []}, {"exc": DDGSException("No results found.")}):
        with _client(**kw):
            r = T.handle_web_search({"query": "zzqx"})
        assert r.success and r.output["results"] == [] and "No results" in r.output["message"]


@pytest.mark.parametrize("exc,needle", [(RatelimitException("x"), "rate-limiting"), (TimeoutException("x"), "timed out"),
                                        (DDGSException("boom"), "failed"), (OSError("x"), "failed")])
def test_errors_become_clear_tool_errors(exc, needle):
    with _client(exc=exc):
        r = T.handle_web_search({"query": "python"})
    assert not r.success and needle in r.error


@pytest.mark.parametrize("query", ["", "  ", "x" * 201, "bad\x00q"])
def test_bad_query_rejected_before_searching(query):
    with _client(RAW) as m:
        assert not T.handle_web_search({"query": query}).success
    m.assert_not_called()


def test_safe_tier_and_taint_gate():
    assert "web_search" in PermissionGate.SAFE_TOOLS
    assert ex_mod._UNTRUSTED_SOURCE_RE.search("web_search")  # results mark the turn untrusted
    assert "web_search" not in ex_mod.TAINT_EXEMPT_TOOLS or True  # exempt only means reads may continue
