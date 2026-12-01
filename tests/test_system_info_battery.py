"""system_info battery reporting (mocked psutil; no hardware needed)."""
from collections import namedtuple
from unittest.mock import patch

import psutil

from src.agent import tools
from src.agent.permissions import PermissionGate

Batt = namedtuple("Batt", "percent secsleft power_plugged")


def _run(batt):
    with patch.object(psutil, "sensors_battery", return_value=batt):
        res = tools.handle_system_info({})
    assert res.success
    return res.output["battery"]


def test_on_battery_with_time_remaining():
    b = _run(Batt(82.0, 2 * 3600 + 15 * 60, False))
    assert b["percent"] == 82 and b["power_plugged"] is False
    assert b["time_remaining"] == "2h 15m" and "discharging" in b["state"]


def test_plugged_in_unlimited():
    b = _run(Batt(100.0, psutil.POWER_TIME_UNLIMITED, True))
    assert b["power_plugged"] is True and "charging" in b["state"]
    assert "unlimited" in b["time_remaining"]


def test_unknown_time_on_battery():
    assert _run(Batt(50.0, psutil.POWER_TIME_UNKNOWN, False))["time_remaining"] == "unknown"


def test_no_battery():
    assert _run(None) == {"present": False}


def test_system_info_stays_safe():
    assert "system_info" in PermissionGate.SAFE_TOOLS
