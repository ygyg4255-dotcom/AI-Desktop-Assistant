"""Battery alerts: one notice per crossing, kept across restarts, and never claimed active when not saved."""
import sqlite3
from types import SimpleNamespace as NS
from unittest import mock

import pytest

import src.agent.executor as executor_mod
from src.agent.approvals import ApprovalManager
from src.agent.executor import AUDIT_TOOLS, AgentExecutor
from src.agent.memory import ConversationMemory
from src.agent.permissions import PermissionGate
from src.agent.tools import create_default_registry
from src.agent.verifiers import check_battery_alert_claim
from src.services import battery_monitor as bm
from src.services.scheduler import get_scheduler, reset_scheduler


def batt(percent, plugged, secs=3600):
    return NS(percent=percent, power_plugged=plugged, secsleft=secs)


def _set(value):
    return mock.patch.object(bm.psutil, "sensors_battery", return_value=value)


def _alert(level, direction="lte", repeat=False, armed=True):
    return {"threshold_percent": level, "direction": direction, "repeat": repeat, "armed": armed}


def _feed(monitor, plugged, *levels):
    """Poll once per level; returns the levels at which something fired."""
    out = []
    for pct in levels:
        with _set(batt(pct, plugged)):
            if monitor.check():
                out.append(pct)
    return out


@pytest.fixture
def mon(monkeypatch):
    reset_scheduler()  # its singleton would still use an earlier test's data dir
    m = bm.BatteryMonitor(notify=mock.MagicMock(), poll_seconds=3600)
    monkeypatch.setattr(bm, "_monitor", m)
    yield m
    m.stop()
    reset_scheduler()


def _restart(old):
    """A new process: a new monitor and scheduler on the same data dir."""
    old.stop()
    reset_scheduler()
    return bm.BatteryMonitor(notify=mock.MagicMock(), poll_seconds=3600)


# --- firing and deduplication -----------------------------------------------------

def test_low_alert_fires_once_and_only_on_battery(mon):
    with _set(batt(50, False)):
        mon.add(40)
    assert _feed(mon, True, 35) == []  # plugged in: no low alert
    with _set(batt(40, False, 7500)):
        assert mon.check() == [_alert(40)]
        assert mon.check() == []
    mon.notify.assert_called_once()
    text = mon.notify.call_args[0][0]
    assert text.startswith("تنبيه البطارية: وصلت نسبة الشحن إلى 40%") and "2 ساعة و5 دقيقة" in text
    assert mon.list() == []


def test_high_alert_fires_only_while_charging(mon):
    with _set(batt(30, True)):
        mon.add(80, "gte")
    assert _feed(mon, False, 85) == []
    assert _feed(mon, True, 80, 81) == [80]
    assert "متصل بالشاحن" in mon.notify.call_args[0][0]


def test_repeating_alert_fires_once_per_crossing(mon):
    with _set(batt(50, False)):
        mon.add(20, repeat=True)
    assert _feed(mon, False, 21, 20, 19, 18) == [20]
    assert mon.list() == [_alert(20, repeat=True, armed=False)]
    assert _feed(mon, False, 21, 20, 21, 19) == []  # 1% jitter is not a new crossing
    assert _feed(mon, False, 60, 25, 19, 18) == [19]
    assert mon.notify.call_count == 2


def test_repeating_alert_at_99_can_fire_again(mon):
    with _set(batt(100, False)):
        mon.add(99, repeat=True)
    assert _feed(mon, False, 99, 98, 100, 99) == [99, 99]


def test_already_past_the_level_waits_for_the_next_crossing(mon):
    with _set(batt(15, False)):
        assert mon.add(20) == _alert(20, armed=False)
    assert _feed(mon, False, 14, 50, 20) == [20]


def test_same_alert_again_is_one_alert_and_keeps_a_pending_crossing(mon):
    with _set(batt(50, False)):
        mon.add(40), mon.add(40), mon.add(90, "gte")
    assert mon.list() == [_alert(40), _alert(90, "gte")]
    with _set(batt(39, False)):  # reached, but not polled yet
        mon.add(40, repeat=True)
        assert mon.check() == [_alert(40, repeat=True)]


def test_failed_notification_does_not_stop_the_other_alerts(mon):
    with _set(batt(50, False)):
        mon.add(40), mon.add(30)
    mon.notify.side_effect = RuntimeError("no network")
    with _set(batt(29, False)):
        assert len(mon.check()) == 2


def test_clear(mon):
    with _set(batt(50, False)):
        mon.add(40), mon.add(90, "gte"), mon.add(10)
    assert mon.clear(40) == 1 and mon.clear(40) == 0
    assert mon.clear() == 2 and mon.list() == []


def test_desktop_without_battery_is_graceful(mon):
    with _set(None):
        with pytest.raises(ValueError, match="no battery"):
            mon.add(40)
        assert mon.check() == []


@pytest.mark.parametrize("level,direction", [(0, "lte"), (100, "lte"), (1, "gte"), (101, "gte"), ("x", "lte"), (None, "lte"), (50, "below")])
def test_invalid_input(mon, level, direction):
    with _set(batt(50, False)), pytest.raises(ValueError):
        mon.add(level, direction)
    assert mon.list() == []


# --- persistence ------------------------------------------------------------------

def test_alerts_survive_a_restart_and_a_crossing_while_off_still_fires(mon):
    with _set(batt(50, False)):
        mon.add(40), mon.add(10, repeat=True)
    again = _restart(mon)
    assert again.list() == [_alert(10, repeat=True), _alert(40)]
    assert _feed(again, False, 30) == [30]
    assert _restart(again).list() == [_alert(10, repeat=True)]  # the fired one does not come back


def test_repeating_alert_does_not_fire_again_after_a_restart_below_the_level(mon):
    with _set(batt(50, False)):
        mon.add(20, repeat=True)
    assert _feed(mon, False, 19) == [19]
    assert _feed(_restart(mon), False, 18, 17) == []


def test_start_watches_saved_alerts_and_the_thread_ends_after_the_last_one(mon):
    with _set(batt(50, False)):
        mon.add(40)
    again = _restart(mon)
    again._poll = 0.01
    with _set(batt(39, False)):
        again.start()
        thread = again._thread
        thread.join(timeout=5)
    assert not thread.is_alive()
    again.notify.assert_called_once()


def test_thread_survives_an_unreadable_database(mon, monkeypatch):
    with _set(batt(50, False)):
        mon.add(40)
    again = _restart(mon)
    again._poll = 0.01
    real, calls = again.check, []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return real()
    monkeypatch.setattr(again, "check", flaky)
    with _set(batt(39, False)):
        again.start()
        again._thread.join(timeout=5)
    again.notify.assert_called_once()


# --- tools ------------------------------------------------------------------------

def _run(name, **params):
    return create_default_registry().get(name).run(params)


def test_tools_set_list_cancel(mon):
    assert {"set_battery_alert", "list_battery_alerts", "cancel_battery_alert"} <= PermissionGate.SAFE_TOOLS
    assert "list_battery_alerts" in AUDIT_TOOLS and "set_battery_alert" not in AUDIT_TOOLS
    with _set(batt(50, False)):
        res = _run("set_battery_alert", threshold_percent=20)
        assert res.success and res.output["alert"] == _alert(20) and "once" in res.output["message"]
        assert _run("set_battery_alert", threshold_percent=80, direction="gte", repeat="true").output["alert"]["repeat"] is True
        assert "direction 'gte'" in _run("set_battery_alert", threshold_percent=70).output["message"]  # wrong way round
    assert [a["threshold_percent"] for a in _run("list_battery_alerts").output["alerts"]] == [20, 70, 80]
    assert not _run("cancel_battery_alert", threshold_percent="abc").success and len(mon.list()) == 3
    assert _run("cancel_battery_alert", threshold_percent=70).output["cancelled"] == 1
    assert _run("cancel_battery_alert").output["cancelled"] == 2
    assert not _run("cancel_battery_alert").success
    assert "No battery alert is saved" in _run("list_battery_alerts").output["message"]
    with _set(None):
        assert not _run("set_battery_alert", threshold_percent=40).success


def test_set_reports_failure_when_the_alert_cannot_be_saved(mon, monkeypatch):
    def locked():
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(get_scheduler(), "connect", locked)
    with _set(batt(50, False)):
        res = _run("set_battery_alert", threshold_percent=20)
    assert not res.success and "NOT saved" in res.error


# --- "active" is only said about a saved alert ------------------------------------

ASK, ASK_AR = "is my battery alert active?", "هل تنبيه البطارية مفعل؟"
CLAIMS = [
    ("Confirmed active.", ASK), ("Yes, it is.", ASK), ("Your battery alert at 20% is active.", ""),
    ("Done! I'll notify you when the battery drops to 20%.", "tell me when the battery hits 20%"),
    ("Done.", "alert me when the battery drops to 20%"), ("✅ تم.", "نبهني لما تصير البطارية 20%"),
    ("I've set a battery alert for 20%.", ""), ("The battery alert is still on.", ""),
    ("نعم، التنبيه مفعّل.", ASK_AR), ("تم تفعيل تنبيه البطارية عند 20%.", ""), ("لا تقلق، تنبيه البطارية نشط.", ""),
    ("سأنبهك عندما تصل البطارية إلى 20%.", "نبهني عند 20%"), ("تم ضبط التنبيه، وسيصلك إشعار عند 20% شحن.", ""),
]


@pytest.mark.parametrize("reply,asked", CLAIMS)
def test_claim_without_a_saved_alert_is_replaced(mon, reply, asked):
    text, note = check_battery_alert_claim(reply, asked, "", [])
    assert text == "" and ("No battery alert is saved" in note or "لا يوجد أي تنبيه بطارية محفوظ" in note)


@pytest.mark.parametrize("reply,asked", CLAIMS)
def test_same_claim_is_left_alone_when_the_alert_is_saved(mon, reply, asked):
    with _set(batt(50, False)):
        mon.add(20)
    assert check_battery_alert_claim(reply, asked, "", []) == (reply, "")


@pytest.mark.parametrize("reply,asked,used", [
    ("No battery alert is active. Want me to create one at 20%?", ASK, []),
    ("The battery alert isn't active.", ASK, []), ("I can set a battery alert if you like.", ASK, []),
    ("Cancelled your battery alert.", "cancel the battery alert", []),
    ("Done.", "cancel the battery alert", ["cancel_battery_alert"]), ("Done.", "tell me a joke", []),
    ("لا يوجد تنبيه بطارية مفعل. هل تريد إنشاءه؟", ASK_AR, []), ("التنبيه غير مفعل.", ASK_AR, []),
    ("تم إلغاء تنبيه البطارية.", "الغ تنبيه البطارية", []),
    ("Battery is at 62%, on battery power.", "what's my battery?", []), ("Wi-Fi is enabled.", ASK, []),
    ("Reminder set. I'll notify you at 17:00 to charge the battery.", "remind me to charge the battery at 5", ["set_reminder"]),
    ("Lockdown is armed. I'll alert you on Telegram.", "arm lockdown", ["lockdown_mode"]),
])
def test_honest_or_unrelated_replies_are_untouched(mon, reply, asked, used):
    assert check_battery_alert_claim(reply, asked, "", used) == (reply, "")


def test_claim_about_another_level_lists_what_is_saved(mon):
    with _set(batt(50, False)):
        mon.add(20)
    text, note = check_battery_alert_claim("Moved the file. Your 40% battery alert is active.", "", "", [])
    assert text == "Moved the file." and "at or below 20%" in note


def test_are_you_sure_after_a_battery_alert_is_covered(mon):
    assert check_battery_alert_claim("نعم، التنبيه مفعل.", "هل أنت متأكد؟", "نبهني عند 20% بطارية سأنبهك", [])[0] == ""


def test_unreadable_store_is_not_confirmed(mon, monkeypatch):
    monkeypatch.setattr(mon, "list", mock.Mock(side_effect=sqlite3.OperationalError("locked")))
    text, note = check_battery_alert_claim("Your battery alert is active.", "", "", [])
    assert text == "" and "can't confirm" in note


def test_executor_turn_corrects_the_claim_unless_the_tool_really_saved_it(mon, monkeypatch, tmp_path):
    monkeypatch.setattr(executor_mod, "update_hud_status", lambda *a, **k: None)
    ex = AgentExecutor(ai_client=mock.MagicMock(), database=None, approvals=ApprovalManager(dispatch=lambda fn: fn()),
                       memory=ConversationMemory(memory_file=tmp_path / "memory.json"))
    say = {"content": [{"type": "text", "text": "Confirmed: your battery alert at 20% is active."}]}
    ex._ai_client.make_tool_request.side_effect = [say]
    reply = ex._process_sync("alert me when the battery drops to 20%").content
    assert "Confirmed" not in reply and "No battery alert is saved" in reply
    assert "Confirmed" not in ex.memory.get_recent_messages()[-1]["content"]  # not repeated from history later

    ex._ai_client.make_tool_request.side_effect = [
        {"content": [{"type": "tool_use", "id": "t1", "name": "set_battery_alert", "input": {"threshold_percent": 20}}]}, say]
    with _set(batt(50, False)):
        reply = ex._process_sync("alert me when the battery drops to 20%").content
    assert "Confirmed" in reply and "No battery alert" not in reply
    assert mon.list() == [_alert(20)]
