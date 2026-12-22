import pytest

from src.services import usage_tracker as ut

U = {"input_tokens": 100, "cache_creation_input_tokens": 10, "cache_read_input_tokens": 50, "output_tokens": 20}


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("ALTRON_DATA_DIR", str(tmp_path))
    yield
    ut.end_turn()


def _fin(tid, level="L2", outcomes=(), reply="ok", **kw):
    return ut.finalize_turn(tid, level_label=level, model="claude-sonnet-5-5", origin="local", compound=False,
                            tainted=False, outcomes=list(outcomes), reply=reply, **kw)


def test_accumulates_onto_active_turn_and_keeps_daily():
    ut.begin_turn("t1")
    ut.record("claude-sonnet-5-5", U)
    ut.record("claude-sonnet-5-5", U)
    ut.end_turn()
    ut.record("claude-sonnet-5-5", U)  # outside a turn: daily only
    rec = _fin("t1")
    assert rec["tokens"] == {"input": 200, "cache_create": 20, "cache_read": 100, "output": 40}
    assert rec["cost"] == pytest.approx(2 * ut.estimate_cost("claude-sonnet-5-5", 100, 10, 50, 20), rel=1e-4)
    assert ut.summarize()["models"]["claude-sonnet-5-5"]["calls"] == 3


def test_rotation_cap(monkeypatch):
    monkeypatch.setattr(ut, "MAX_TURNS", 3)  # each turn rewrites the JSON file
    for i in range(ut.MAX_TURNS + 5):
        ut.begin_turn(f"t{i}")
        ut.end_turn()
        _fin(f"t{i}")
    turns = ut._load()["turns"]
    assert len(turns) == ut.MAX_TURNS and turns[-1]["turn_id"] == f"t{ut.MAX_TURNS + 4}"


def test_recovery_and_escalation_flags():
    assert _fin("a", outcomes=[("x", False), ("x", True)])["first_try_recovered"] is True
    assert _fin("b", outcomes=[("x", True), ("x", False)])["first_try_recovered"] is False
    assert _fin("c")["unnecessary_escalation"] is True
    assert _fin("d", level="L1")["unnecessary_escalation"] is False
    assert _fin("e", outcomes=[("x", False)])["unnecessary_escalation"] is False
    assert _fin("f", reply="x" * 181)["unnecessary_escalation"] is False
    assert _fin("g", reply=None)["unnecessary_escalation"] is False


def test_summarize_turns_six_metrics():
    ut.begin_turn("a")
    ut.record("claude-sonnet-5-5", U)
    ut.record_latency("a", 800)
    ut.end_turn()
    _fin("a", outcomes=[("x", False), ("x", True)])
    _fin("b", outcomes=[("y", True)])
    _fin("c", level="L1")
    s = ut.summarize_turns()
    assert s["turns"] == 3
    assert s["avg_tokens_per_task"] == pytest.approx(180 / 3)
    assert s["avg_cost_per_task"] > 0
    assert s["avg_voice_latency_ms"] == 800
    assert s["tool_success_rate"] == pytest.approx(2 / 3, abs=1e-3)
    assert s["unnecessary_escalation_rate"] == pytest.approx(1 / 2)  # b escalated, a did not; L1 excluded
    assert s["first_try_error_recovery_rate"] == 1.0


def test_summarize_turns_empty():
    assert ut.summarize_turns()["avg_tokens_per_task"] is None
