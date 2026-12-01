"""Headless web search through the ``ddgs`` package (plain HTTP, never opens a browser).

Only api-less DuckDuckGo endpoints are used; results are normalised to title/url/snippet.
"""
from typing import List
from urllib.parse import urlparse

MAX_RESULTS_LIMIT = 8
MAX_QUERY_CHARS = 200


class WebSearchError(ValueError):
    """The query is invalid or the search could not be completed (message is user-safe)."""


def search(query: str, limit: int = 5) -> List[dict]:
    """Return up to ``limit`` results as dicts with title, url and snippet."""
    from ddgs import DDGS
    from ddgs.exceptions import DDGSException, RatelimitException, TimeoutException

    text = str(query or "").strip()
    if not text:
        raise WebSearchError("A search query is required.")
    if len(text) > MAX_QUERY_CHARS or any(ord(ch) < 32 for ch in text):
        raise WebSearchError("That search query is too long or contains control characters.")
    limit = max(1, min(int(limit), MAX_RESULTS_LIMIT))
    try:
        raw = DDGS(timeout=15).text(text, max_results=limit) or []
    except RatelimitException:
        raise WebSearchError("The search engine is rate-limiting requests. Wait a minute and try again.")
    except TimeoutException:
        raise WebSearchError("The web search timed out. Try again.")
    except DDGSException as err:
        # ddgs raises this for "No results found" as well as for network failures.
        if "no results" in str(err).lower():
            return []
        raise WebSearchError("The web search request failed. Check the internet connection and try again.")
    except OSError:
        raise WebSearchError("The web search request failed. Check the internet connection and try again.")
    results: List[dict] = []
    for item in raw:
        url = str(item.get("href") or item.get("url") or "")
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            continue
        results.append({"title": str(item.get("title", ""))[:200], "url": url,
                        "snippet": str(item.get("body") or item.get("snippet") or "")[:400]})
    return results[:limit]
