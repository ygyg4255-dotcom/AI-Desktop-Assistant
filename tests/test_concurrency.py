"""Multi-channel concurrency: HUD / Telegram / voice / approval-resume share one executor."""
import threading
import time

import pytest

from tests.test_compound_tasks import MSG, _text, _tu, make_agent  # noqa: F401  (fixture re-export)


def _wait(cond, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end and not cond():
        time.sleep(0.01)
    assert cond(), "timed out"


def test_hud_and_telegram_simultaneous_no_origin_bleed(make_agent):
    ex = make_agent()
    seen = []

    def model(*a, **k):
        o = ex._origin
        time.sleep(0.1)
        seen.append((o, ex._origin))  # origin must be unchanged mid-turn
        return _text(f"reply:{o}")

    ex._ai_client.make_tool_request.side_effect = model
    futs = {o: ex.process(f"msg from {o}", origin=o) for o in ("hud", "telegram")}
    for o, f in futs.items():
        assert f.result(timeout=10).content == f"reply:{o}"
    assert sorted(seen) == [("hud", "hud"), ("telegram", "telegram")]


def test_voice_request_waits_for_running_task(make_agent):
    ex = make_agent()
    gate, started, order = threading.Event(), threading.Event(), []

    def model(*a, **k):
        o = ex._origin
        order.append(f"start:{o}")
        if o == "hud":
            started.set()
            gate.wait(5)
        order.append(f"end:{o}")
        return _text(o)

    ex._ai_client.make_tool_request.side_effect = model
    f1 = ex.process("long task", origin="hud")
    assert started.wait(5)
    f2 = ex.process("hey altron", origin="voice")
    time.sleep(0.2)
    assert not f2.done() and order == ["start:hud"]  # voice is queued, not interleaved
    gate.set()
    assert f1.result(timeout=5).content == "hud" and f2.result(timeout=5).content == "voice"
    assert order == ["start:hud", "end:hud", "start:voice", "end:voice"]


def test_cancel_active_turn_queued_request_still_runs_cleanly(make_agent):
    ex = make_agent()
    gate, started = threading.Event(), threading.Event()

    def model(*a, **k):
        if ex._origin == "hud":
            started.set()
            gate.wait(5)
            return _tu(1, "app_close")  # would loop on; cancel must stop it
        return _text("second ok")

    ex._ai_client.make_tool_request.side_effect = model
    f1 = ex.process("first", origin="hud")
    assert started.wait(5)
    f2 = ex.process("second", origin="telegram")
    ex.cancel()
    gate.set()
    f1.result(timeout=5)
    r2 = f2.result(timeout=5)
    assert r2.content == "second ok" and not r2.error  # cancel flag did not leak into the queued turn
    assert ex._cancel_flag is False


def test_approval_resume_waits_for_lock_and_keeps_origins(make_agent):
    ex = make_agent(gated_name="window_hide")
    resumed = []
    ex.on_resume_complete = lambda res, origin: resumed.append((res.content, origin))
    gate, hud_started = threading.Event(), threading.Event()

    def model(*a, **k):
        o = ex._origin
        if o == "hud":
            hud_started.set()
            gate.wait(5)
            return _text("hud reply")
        msgs = str(a[0]["messages"][-1]["content"])
        if "Approved step finished" in msgs:
            return _text("resumed done")
        return _tu(1, "window_hide")

    ex._ai_client.make_tool_request.side_effect = model
    resp = ex._process_sync(MSG, origin="telegram")
    assert resp.error == "awaiting approval"
    (req,) = ex.approvals.list_pending()

    f_hud = ex.process("status?", origin="hud")
    assert hud_started.wait(5)
    t = threading.Thread(target=ex.approvals.resolve, args=(req["id"], True, "telegram", req["args_hash"]))
    t.start()
    time.sleep(0.2)
    assert resumed == [] and ex._origin == "hud"  # resume is blocked; HUD state untouched
    gate.set()
    assert f_hud.result(timeout=5).content == "hud reply"
    t.join(5)
    _wait(lambda: resumed)
    assert resumed == [("resumed done", "telegram")]
    assert "window_hide" in ex.calls
