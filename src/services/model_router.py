"""Provider router: the active AI provider (AI_PROVIDER) serves every request.

``anthropic`` (default) delegates to ``AIClient`` untouched, so prompt caching is unchanged.
``openai`` / ``gemini`` / ``ollama`` / ``custom`` go through the stdlib OpenAI-compatible
adapter. ``configure()`` re-reads .env, so a HUD save switches provider live. Every other
attribute is delegated to the Anthropic client, so the executor needs no changes.

``route()`` names the task and model for a turn. When a request fails because the provider is down or
overloaded (or the daily spending cap refuses it: local backup only), it is retried on the other Claude model (only with ALTRON_AUTO_ROUTE on and no manual model),
then on AI_FALLBACK_PROVIDER (opt-in, default none). See ``_fallbacks`` for what is never allowed.
"""

import re
from typing import Callable, List, NamedTuple, Optional, Tuple

from src.config.log import get_logger
from src.config.settings import DEFAULT_FAST_MODEL, PROVIDER_ENV, get_active_provider, get_config_value, get_provider_config
from src.services import usage_tracker
from src.services.ai_client import RETRYABLE_HTTP
from src.services.openai_compat import OpenAICompatClient, is_loopback_url  # noqa: F401 - re-export

logger = get_logger(__name__)

# decide_turn() reason -> task; every other reason (compound, multi_pack, tainted_resume, deep_history) is "analysis".
_TASKS = {"local_intent": "local", "default": "chat", "code_pack": "coding",
          "research": "research", "url_or_attachment": "research"}
_ANALYSIS_RE = re.compile(r"\banaly[sz]e\b|(?<!م)حلّ?ل", re.IGNORECASE)
_HTTP_RE = re.compile(r"HTTP (\d{3})")


class Route(NamedTuple):
    task: str      # "local" (no API call), "chat", "coding", "research" or "analysis"
    provider: str
    model: str
    reason: str    # fixed code from decide_turn(); never contains message text
    level: str     # "L1", "L2" or "L3" from decide_turn()


def _compat_client(provider: str) -> OpenAICompatClient:
    c = get_provider_config(provider)
    kw = {}
    if provider == "ollama":  # local models should fail fast; OLLAMA_TIMEOUT overrides
        try:
            kw["timeout"] = float(get_config_value("OLLAMA_TIMEOUT", default="30"))
        except (TypeError, ValueError):
            kw["timeout"] = 30.0
    return OpenAICompatClient(provider, c["base_url"], c["api_key"], c["model"], **kw)


def _is_local(client) -> bool:
    return isinstance(client, OpenAICompatClient) and is_loopback_url(client._base_url)


class ModelRouter:
    def __init__(self, anthropic_client, provider: Optional[str] = None):
        self._anthropic = anthropic_client
        self._cancelled = False
        self._on_primary = False  # auto-routing: a heavy turn was recent, so chat stays on the primary model
        self._chat_streak = 0     # chat turns in a row spent on the primary model since then
        self.configure(provider)

    def configure(self, provider: Optional[str] = None) -> None:
        """(Re)select the provider live; None reads AI_PROVIDER from .env/environment."""
        provider = provider if provider in PROVIDER_ENV else get_active_provider()
        self.provider = provider
        self._compat = _compat_client(provider) if provider != "anthropic" else None
        self._fallback = self._named_fallback()
        logger.info("AI provider: %s", provider)

    def _named_fallback(self):
        """Client for AI_FALLBACK_PROVIDER, or None when it is unset or unusable."""
        name = get_config_value("AI_FALLBACK_PROVIDER", default="").strip().lower()
        if not name or name == self.provider:
            return None
        c = get_provider_config(name) if name in PROVIDER_ENV else {}
        if not c.get("model") or (name in ("anthropic", "openai", "gemini") and not c["api_key"]):
            logger.warning("AI_FALLBACK_PROVIDER ignored: unknown provider, or its model or API key is missing")
            return None
        client = self._anthropic if name == "anthropic" else _compat_client(name)
        if _is_local(self._compat) and not _is_local(client):
            logger.warning("AI_FALLBACK_PROVIDER ignored: a local model's conversation is never sent to the cloud")
            return None
        return client

    def __getattr__(self, name):  # only called for attributes not defined here
        return getattr(self._anthropic, name)

    @property
    def manual_model(self) -> Optional[str]:  # stored on the client, whose update_config() clears it
        return self._anthropic.manual_model

    @manual_model.setter
    def manual_model(self, model: Optional[str]) -> None:
        self._anthropic.manual_model = model

    @property
    def active_model(self) -> str:
        return self._client()._model

    def _client(self):
        return self._compat or self._anthropic

    def _claude_pair(self) -> Optional[Tuple[str, str]]:
        """(primary, fast) when the router may choose between them, else None."""
        on = get_config_value("ALTRON_AUTO_ROUTE", default="false").strip().lower() in ("1", "true", "yes", "on")
        if not on or self.provider != "anthropic" or self.manual_model:
            return None
        return get_provider_config("anthropic")["model"], get_config_value("AI_FAST_MODEL", default=DEFAULT_FAST_MODEL)

    def route(self, message: str, **signals) -> Route:
        """Task and model for one turn; takes the signals of ``decide_turn``. Call it once per turn: it counts
        chat turns to decide when to return to the fast model (see ``_use_primary``)."""
        from src.agent.complexity import decide_turn  # lazy: the agent package imports services
        level, reason = decide_turn(message, **signals)
        task = _TASKS.get(reason, "analysis")
        if task == "local":
            return Route(task, "local", "local", reason, level)
        if reason == "research" and _ANALYSIS_RE.search(message):
            task = "analysis"
        pair = self._claude_pair()
        model = pair[0 if self._use_primary(task) else 1] if pair else self.active_model
        logger.info("Route: task=%s reason=%s model=%s", task, reason, model)
        return Route(task, self.provider, model, reason, level)

    def _use_primary(self, task: str) -> bool:
        """Heavy tasks use the primary model; chat after one stays there until the
        ALTRON_AUTO_ROUTE_DEMOTE_AFTER-th chat turn in a row, so a conversation does not flip between models."""
        if task != "chat":
            self._on_primary, self._chat_streak = True, 0
        elif self._on_primary:
            try:
                after = max(1, int(get_config_value("ALTRON_AUTO_ROUTE_DEMOTE_AFTER", default="3")))
            except ValueError:
                after = 3
            self._chat_streak += 1
            if self._chat_streak >= after:
                self._on_primary, self._chat_streak = False, 0
        return self._on_primary

    def _fallbacks(self, payload, err: Exception) -> List[tuple]:
        """(client, model) to try after ``err``, in order: same company first, then the named provider."""
        http = _HTTP_RE.match(str(err))
        if http and int(http[1]) not in RETRYABLE_HTTP:
            return []  # bad key or bad request: another provider would only hide it
        over_budget = bool(usage_tracker.budget_notice())  # every paid model is refused then, only a local one can answer
        out: List[tuple] = []
        pair = self._claude_pair()
        if pair and not over_budget and (http or "Stream error" in str(err)):  # Anthropic answered, so its other model may work
            primary, fast = pair
            used = payload.get("model") or self.active_model
            other = primary if used == fast else fast
            if other != used:
                out.append((self._anthropic, other))
        if self._fallback and (not over_budget or _is_local(self._fallback)):
            out.append((self._fallback, self._fallback._model))
        return out

    def _request(self, method: str, payload, spoken=(), **kw):
        # shortcut: each request tries the failed provider first, add a cooldown if outages make turns too slow.
        self._cancelled = False
        try:
            return getattr(self._client(), method)(payload, **kw)
        except (OSError, usage_tracker.BudgetError) as err:  # outage or spending cap; a user cancel is another RuntimeError
            for client, model in self._fallbacks(payload, err):
                if self._cancelled or spoken:  # text already delivered must not be answered twice
                    break
                logger.warning("AI request failed (%s); falling back to %s", type(err).__name__, model)
                try:
                    return getattr(client, method)({**payload, "model": model}, **kw)
                except (OSError, ValueError, usage_tracker.BudgetError) as fb_err:
                    logger.warning("Fallback to %s failed too (%s)", model, type(fb_err).__name__)
            raise

    def make_tool_request(self, payload, max_attempts: int = 3, backoff: float = 1.5):
        return self._request("make_tool_request", payload, max_attempts=max_attempts, backoff=backoff)

    def stream_tool_request(self, payload, on_text: Optional[Callable[[str], None]] = None,
                            max_attempts: int = 3, backoff: float = 1.5):
        spoken: List[bool] = []

        def feed(text: str) -> None:
            spoken.append(True)
            on_text(text)
        return self._request("stream_tool_request", payload, spoken, on_text=feed if on_text else None,
                             max_attempts=max_attempts, backoff=backoff)

    def cancel(self) -> None:
        self._cancelled = True
        self._anthropic.cancel()
        for client in (self._compat, self._fallback):
            if client:
                client.cancel()
