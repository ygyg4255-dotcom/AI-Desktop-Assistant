"""Daily Anthropic token/cost tracker: one small JSON file, thread-safe, atomic writes.

File shape: {"YYYY-MM-DD": {"<model>": {calls, input, cache_create, cache_read, output, cost}},
             "turns": [<per-turn baseline record>, ... capped at MAX_TURNS]}
"""
import json
import math
import os
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any, Dict, Optional

from src.config.log import get_logger
from src.config.paths import runtime_file
from src.config.settings import get_config_value
from src.storage.state_files import read_json_state

logger = get_logger(__name__)

# USD per million tokens: (input, output, cache read). Cache write = 1.25x input (the 5-minute cache AIClient uses).
# Read on 2026-12-23 from platform.claude.com/docs/en/about-claude/pricing and developers.openai.com. The first match wins.
PRICES = (
    ("ollama/", (0.0, 0.0, 0.0)),  # runs on this PC
    ("opus-5-6", (4.0, 20.0, 0.20)), ("opus-5-5", (4.0, 20.0, 0.20)), ("opus-5", (5.0, 25.0, 0.50)),
    ("opus-4-8", (5.0, 25.0, 0.50)), ("opus-4-7", (5.0, 25.0, 0.50)), ("opus-4-6", (5.0, 25.0, 0.50)),
    ("opus-4-5", (5.0, 25.0, 0.50)),
    ("sonnet-5-6", (2.0, 10.0, 0.10)), ("sonnet-5-5", (2.0, 10.0, 0.10)), ("sonnet-5", (2.0, 10.0, 0.20)),
    ("haiku-5-5", (0.10, 0.50, 0.01)),
    ("fable-5-2", (8.0, 40.0, 0.20)), ("mythos-5-2", (8.0, 40.0, 0.20)),
    ("fable-5-1", (10.0, 50.0, 0.25)), ("mythos-5-1", (10.0, 50.0, 0.25)),
    ("gpt-4o-mini", (0.15, 0.60, 0.075)),
    # Any other model of a family: its dearest listed price, so an unknown model never looks cheaper than it is.
    ("opus", (15.0, 75.0, 1.50)), ("sonnet", (3.0, 15.0, 0.30)), ("haiku", (1.0, 5.0, 0.10)),
    ("fable", (10.0, 50.0, 1.00)), ("mythos", (10.0, 50.0, 1.00)),
)
HAIKU_5_5_LONG = (0.50, 2.50, 0.05)  # haiku-5-5 when one request's prompt, cache included, is over LONG_PROMPT tokens
LONG_PROMPT = 100_000
UNLISTED = (3.0, 15.0, 0.30)  # an assumption, not a provider rate: no verified price (gemini-2.5-flash, custom models)
_lock = threading.Lock()
_warned_day = ""
_last_budget = 0.0  # last cap read from .env, kept while .env is locked
_seen = ("", 0.0)  # (day, spend this process knows of): still counts when the usage file is locked or was reset
MAX_TURNS = 2000
SHORT_REPLY_CHARS = 180
_tls = threading.local()  # .turn_id: the turn this thread is working on
_open: Dict[str, Dict[str, Any]] = {}  # turn_id -> running totals until finalize_turn
_stt_done: Optional[float] = None  # perf_counter of the last STT completion, consumed by the next voice turn


def _new_acc() -> Dict[str, Any]:
    return {"input": 0, "cache_create": 0, "cache_read": 0, "output": 0, "cost": 0.0, "voice_latency_ms": None}


def begin_turn(turn_id: str) -> None:
    _tls.turn_id = turn_id
    with _lock:
        _open[turn_id] = _new_acc()


def end_turn() -> None:
    _tls.turn_id = None


def current_turn_id() -> Optional[str]:
    return getattr(_tls, "turn_id", None)


def mark_stt_done() -> None:
    global _stt_done
    _stt_done = time.perf_counter()


def take_stt_done() -> Optional[float]:
    global _stt_done
    t, _stt_done = _stt_done, None
    return t


def record_latency(turn_id: str, ms: float) -> None:
    with _lock:
        acc = _open.get(turn_id)
        if acc is not None and acc["voice_latency_ms"] is None:
            acc["voice_latency_ms"] = round(float(ms), 1)


class BudgetError(RuntimeError):
    """A paid model call was refused. ``kind`` picks the reply in executor.describe_provider_error."""

    def __init__(self, message: str, kind: str = "budget"):
        super().__init__(message)
        self.kind = kind


def _price(model: str, prompt_tokens: int = 0) -> tuple:
    m = (model or "").lower().replace(".", "-")
    if "haiku-5-5" in m and prompt_tokens > LONG_PROMPT:
        return HAIKU_5_5_LONG
    return next((p for k, p in PRICES if k in m), UNLISTED)


def estimate_cost(model: str, inp: int, cache_create: int, cache_read: int, out: int) -> float:
    """USD for ONE request (haiku-5-5 is priced by the size of each prompt)."""
    pin, pout, pread = _price(model, inp + cache_create + cache_read)
    return (inp * pin + cache_create * pin * 1.25 + cache_read * pread + out * pout) / 1_000_000


def _load() -> Dict[str, Any]:
    """Call under _lock: a corrupt file is moved aside, which must not race a save."""
    return read_json_state(runtime_file("usage_stats.json"), dict)


def _save(data: Dict[str, Any]) -> None:
    path = runtime_file("usage_stats.json")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def _budget() -> float:
    """The daily cap in USD, 0 = off. Raises BudgetError when it is set but is not a number."""
    global _last_budget
    try:
        raw = get_config_value("ALTRON_DAILY_BUDGET_USD", default="0", strict=True)
    except (OSError, UnicodeDecodeError):
        return _last_budget
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if math.isnan(value):  # a typo must not silently remove the cap
        raise BudgetError("ALTRON_DAILY_BUDGET_USD is not a number, so paid AI calls are refused. Write it like 2.50.",
                          "budget_invalid")
    _last_budget = max(0.0, value)
    return _last_budget


def today_cost(data: Optional[Dict[str, Any]] = None, day: Optional[str] = None) -> float:
    data = _load() if data is None else data
    return sum(m.get("cost", 0.0) for m in data.get(day or date.today().isoformat(), {}).values())


def budget_notice(data: Optional[Dict[str, Any]] = None) -> str:
    try:
        budget = _budget()
    except BudgetError as err:
        return str(err)
    spent = today_cost(data)
    if budget > 0 and spent >= budget:
        return (f"Budget notice: today's estimated API spend ${spent:.2f} exceeds the daily budget ${budget:.2f}. "
                "Paid AI calls are refused until tomorrow.")
    return ""


def _seen_today() -> float:
    return _seen[1] if _seen[0] == date.today().isoformat() else 0.0


def check_budget() -> None:
    """Raise BudgetError once today's estimated spend has reached ALTRON_DAILY_BUDGET_USD. Call before every paid request.

    shortcut: a call's cost is known only when it ends, so calls already running can pass the cap; reserve an
    estimate per call if that overshoot ever matters."""
    budget = _budget()
    if budget <= 0:
        return
    with _lock:
        spent = _seen_today()
        try:
            spent = max(spent, today_cost(_load()))
        except OSError as err:
            logger.debug("usage file not readable, using this session's total: %s", type(err).__name__)
    if spent >= budget:
        raise BudgetError(f"Daily budget reached: today's estimated AI spend is ${spent:.2f} and the limit "
                          f"(ALTRON_DAILY_BUDGET_USD) is ${budget:.2f}.")


def record(model: str, usage: Dict[str, Any]) -> None:
    """Add one API call to today's totals. Never raises (tracking must not break a reply)."""
    global _warned_day, _seen
    try:
        def n(key: str) -> int:
            try:
                return int(usage.get(key) or 0)
            except (TypeError, ValueError):
                return 0
        inp, cc, cr, out = (n("input_tokens"), n("cache_creation_input_tokens"),
                            n("cache_read_input_tokens"), n("output_tokens"))
        day = date.today().isoformat()
        cost = estimate_cost(model, inp, cc, cr, out)
        with _lock:
            _seen = (day, _seen_today() + cost)
            acc = _open.get(current_turn_id() or "")
            if acc is not None:
                acc["input"] += inp
                acc["cache_create"] += cc
                acc["cache_read"] += cr
                acc["output"] += out
                acc["cost"] += cost
            data = _load()
            row = data.setdefault(day, {}).setdefault(
                model or "unknown", {"calls": 0, "input": 0, "cache_create": 0, "cache_read": 0, "output": 0, "cost": 0.0})
            row["calls"] += 1
            row["input"] += inp
            row["cache_create"] += cc
            row["cache_read"] += cr
            row["output"] += out
            row["cost"] += cost
            _save(data)
            notice = budget_notice(data)
        if notice and _warned_day != day:
            _warned_day = day
            logger.warning(notice)
    except Exception:
        logger.debug("usage tracking failed", exc_info=True)


def summarize(days: int = 1) -> Dict[str, Any]:
    """Per-model totals over the last ``days`` days (1 = today) plus cache hit rate and cost."""
    days = max(1, min(int(days or 1), 365))
    with _lock:
        data = _load()
    wanted = {(date.today() - timedelta(d)).isoformat() for d in range(days)}
    models: Dict[str, Dict[str, Any]] = {}
    for day in wanted & data.keys():
        for model, r in data[day].items():
            t = models.setdefault(model, {"calls": 0, "input": 0, "cache_create": 0, "cache_read": 0, "output": 0, "cost": 0.0})
            for k in t:
                t[k] += r.get(k, 0)
    for t in models.values():
        prompt = t["input"] + t["cache_create"] + t["cache_read"]
        t["cache_hit_rate"] = f"{(t['cache_read'] / prompt * 100) if prompt else 0:.0f}%"
        t["cost_usd"] = round(t.pop("cost"), 4)
    out: Dict[str, Any] = {"days": days, "models": models,
                           "total_cost_usd": round(sum(t["cost_usd"] for t in models.values()), 4)}
    notice = budget_notice(data)
    if notice:
        out["notice"] = notice
    return out


def finalize_turn(turn_id: str, *, level_label: str, model: str, origin: str, compound: bool, tainted: bool,
                  outcomes: list, reply: Optional[str]) -> Optional[Dict[str, Any]]:
    """Close a turn and append its baseline record (rotating at MAX_TURNS). ``outcomes`` is [(tool, ok)].
    ``reply`` is None when the turn raised. Never raises."""
    try:
        with _lock:
            acc = _open.pop(turn_id, None) or _new_acc()
            fails = [n for n, ok in outcomes if not ok]
            recovered = any(ok and n in {m for m, o in outcomes[:i] if not o}
                            for i, (n, ok) in enumerate(outcomes))
            calls = len(outcomes)
            rec = {
                "turn_id": turn_id, "ts": datetime.now().isoformat(timespec="seconds"),
                "level_label": level_label, "model": model, "origin": origin,
                "compound": bool(compound), "tainted": bool(tainted),
                "tokens": {k: acc[k] for k in ("input", "cache_create", "cache_read", "output")},
                "cost": round(acc["cost"], 6), "voice_latency_ms": acc["voice_latency_ms"],
                "tool_calls": calls, "tool_successes": calls - len(fails), "tool_failures": len(fails),
                "first_try_recovered": recovered,
                "unnecessary_escalation": (level_label in ("L2", "L3") and reply is not None and calls <= 1
                                           and not fails and len(reply) <= SHORT_REPLY_CHARS),
            }
            data = _load()
            turns = data.get("turns")
            turns = turns if isinstance(turns, list) else []
            turns.append(rec)
            data["turns"] = turns[-MAX_TURNS:]
            _save(data)
        return rec
    except Exception:
        logger.debug("turn finalize failed", exc_info=True)
        return None


def summarize_turns(days: int = 7) -> Dict[str, Any]:
    """The 6 baseline KPIs over the last ``days`` days (None where there is no data)."""
    days = max(1, min(int(days or 7), 365))
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    with _lock:
        data = _load()
    turns = [t for t in (data.get("turns") or []) if isinstance(t, dict) and t.get("ts", "") >= cutoff]

    def avg(vals: list) -> Optional[float]:
        return round(sum(vals) / len(vals), 4) if vals else None

    def rate(num: int, den: int) -> Optional[float]:
        return round(num / den, 4) if den else None

    calls = sum(t.get("tool_calls", 0) for t in turns)
    with_fail = [t for t in turns if t.get("tool_failures", 0) > 0]
    return {
        "days": days, "turns": len(turns),
        "avg_tokens_per_task": avg([sum((t.get("tokens") or {}).values()) for t in turns]),
        "avg_cost_per_task": avg([t.get("cost", 0.0) for t in turns]),
        "avg_voice_latency_ms": avg([t["voice_latency_ms"] for t in turns if t.get("voice_latency_ms") is not None]),
        "tool_success_rate": rate(sum(t.get("tool_successes", 0) for t in turns), calls),
        "unnecessary_escalation_rate": rate(sum(1 for t in turns if t.get("unnecessary_escalation")),
                                            sum(1 for t in turns if t.get("level_label") in ("L2", "L3"))),
        "first_try_error_recovery_rate": rate(sum(1 for t in with_fail if t.get("first_try_recovered")), len(with_fail)),
    }
