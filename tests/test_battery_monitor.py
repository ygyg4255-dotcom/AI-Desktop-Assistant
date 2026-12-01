from types import SimpleNamespace as NS
from unittest import mock

import pytest

from src.agent import tools as T
from src.agent.permissions import PermissionGate
from src.services import battery_monitor as bm


def batt(percent, plugged, secs=3600):
    return NS(percent=percent, power_plugged=plugged, secsleft=secs)


@pytest.fixture
def mon():
    m = bm.BatteryMonitor(notify=mock.MagicMock(), poll_seconds=3600)
    yield m
    m.stop()


def _set(value):
    return mock.patch.object(bm.psutil, "sensors_battery", return_value=value)


def test_below_fires_once_only_on_battery(mon):
    with _set(batt(50, False)):
        mon.add(40, "below")
    with _set(batt(35, True)):
        assert mon.check() == []  # plugged in: no "below" alert
    with _set(batt(40, False, 7500)):
        assert len(mon.check()) == 1
        assert mon.check() == []  # one-shot: never repeats
    text = mon.notify.call_args[0][0]
    assert text.startswith("تنبيه البطارية: وصلت نسبة الشحن إلى 40%") and "2 ساعة و5 دقيقة" in text
    assert mon.list() == []


def test_above_fires_only_while_charging(mon):
    with _set(batt(30, True)):
        mon.add(80, "above")
    with _set(batt(85, False)):
        assert mon.check() == []
    with _set(batt(80, True)):
        assert mon.check() == [{"percent": 80, "mode": "above"}]
    assert "متصل بالشاحن" in mon.notify.call_args[0][0]


@pytest.mark.parametrize("pct,current,expected", [(80, 50, "above"), (30, 50, "below"), (50, 50, "below")])
def test_auto_mode_inference(mon, pct, current, expected):
    with _set(batt(current, False)):
        assert mon.add(pct)["mode"] == expected


def test_list_clear_and_dedupe(mon):
    with _set(batt(50, False)):
        mon.add(40, "below"), mon.add(40, "below"), mon.add(90, "above")
    assert len(mon.list()) == 2
    assert mon.clear(40) == 1 and mon.list() == [{"percent": 90, "mode": "above"}]
    assert mon.clear() == 1 and mon.list() == []


def test_desktop_without_battery_is_graceful(mon):
    with _set(None):
        with pytest.raises(ValueError, match="no battery"):
            mon.add(40)
        assert mon.check() == []


@pytest.mark.parametrize("pct", [0, 101, "x"])
def test_invalid_percent(mon, pct):
    with _set(batt(50, False)), pytest.raises(ValueError):
        mon.add(pct)


def test_tool_is_safe_and_works(monkeypatch):
    assert "battery_alert" in PermissionGate.SAFE_TOOLS
    m = bm.BatteryMonitor(poll_seconds=3600)
    monkeypatch.setattr(T.system, "get_battery_monitor", lambda: m)
    try:
        with _set(batt(50, False)):
            r = T.handle_battery_alert({"action": "set", "percent": 80})
            assert r.success and r.output["alert"]["mode"] == "above"
        assert T.handle_battery_alert({"action": "list"}).output["alerts"] == [{"percent": 80, "mode": "above"}]
        assert T.handle_battery_alert({"action": "clear"}).output["cleared"] == 1
        with _set(None):
            assert not T.handle_battery_alert({"action": "set", "percent": 40}).success
    finally:
        m.stop()
