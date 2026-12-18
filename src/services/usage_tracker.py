"""Daily Anthropic token/cost tracker: one small JSON file, thread-safe, atomic writes.

File shape: {"YYYY-MM-DD": {"<model>": {calls, input, cache_create, cache_read, output, cost}},
             "turns": [<per-turn baseline record>, ... capped at MAX_TURNS]}
"""
import json
import os
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any, Dict, Optional

from src.config.log import get_logger
from src.config.paths import runtime_file
from src.config.settings import get_config_value

logger = get_logger(__name__)

# USD per million tokens: (input, output). Cache write = 1.25x input, cache read = 0.1x input.
# shortcut: list prices as of writing, update when pricing changes; unknown models use the Sonnet row.
PRICES = {"opus": (15.0, 75.0), "sonnet": (3.0, 15.0), "haiku": (1.0, 5.0)}
_lock = threading.Lock()
_warned_day = ""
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


def _price(model: str) -> tuple:
    m = (model or "").lower()
    return next((p for k, p in PRICES.items() if k in m), PRICES["sonnet"])


def estimate_cost(model: str, inp: int, cache_create: int, cache_read: int, out: int) -> float:
    pin, pout = _price(model)
    return (inp * pin + cache_create * pin * 1.25 + cache_read * pin * 0.1 + out * pout) / 1_000_000


def _load() -> Dict[str, Any]:
    try:
        data = json.loads(runtime_file("usage_stats.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as err:
        logger.warning("usage_stats.json unreadable, starting fresh: %s", err)
        return {}


def _save(data: Dict[str, Any]) -> None:
    path = runtime_file("usage_stats.json")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def _budget() -> float:
    try:
        return float(get_config_value("ALTRON_DAILY_BUDGET_USD", default="0") or 0)
    except ValueError:
        return 0.0


def today_cost(data: Optional[Dict[str, Any]] = None, day: Optional[str] = None) -> float:
    data = _load() if data is None else data
    return sum(m.get("cost", 0.0) for m in data.get(day or date.today().isoformat(), {}).values())


def budget_notice(data: Optional[Dict[str, Any]] = None) -> str:
    budget = _budget()
    spent = today_cost(data)
    if budget > 0 and spent > budget:
        return f"Budget notice: today's estimated API spend ${spent:.2f} exceeds the daily budget ${budget:.2f}."
    return ""


def record(model: str, usage: Dict[str, Any]) -> None:
    """Add one API call to today's totals. Never raises (tracking must not break a reply)."""
    global _warned_day
    try:
        def n(key: str) -> int:
            try:
                return int(usage.get(key) or 0)
            except (TypeError, ValueError):
                return 0
        inp, cc, cr, out = (n("input_tokens"), n("cache_creation_input_tokens"),
                            n("cache_read_input_tokens"), n("output_tokens"))
        day = date.today().isoformat()
        with _lock:
            acc = _open.get(current_turn_id() or "")
            if acc is not None:
                acc["input"] += inp
                acc["cache_create"] += cc
                acc["cache_read"] += cr
                acc["output"] += out
                acc["cost"] += estimate_cost(model, inp, cc, cr, out)
            data = _load()
            row = data.setdefault(day, {}).setdefault(
                model or "unknown", {"calls": 0, "input": 0, "cache_create": 0, "cache_read": 0, "output": 0, "cost": 0.0})
            row["calls"] += 1
            row["input"] += inp
            row["cache_create"] += cc
            row["cache_read"] += cr
            row["output"] += out
            row["cost"] += estimate_cost(model, inp, cc, cr, out)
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
    turns = [t for t in (_load().get("turns") or []) if isinstance(t, dict) and t.get("ts", "") >= cutoff]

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
