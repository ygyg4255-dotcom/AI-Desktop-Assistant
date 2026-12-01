"""system_info battery reporting (mocked psutil; no hardware needed)."""
from collections import namedtuple
from unittest.mock import patch

import psutil
import pytest

from src.agent import tools
from src.agent.permissions import PermissionGate

Batt = namedtuple("Batt", "percent secsleft power_plugged")


@pytest.fixture(autouse=True)
def _no_real_powercfg():
    tools._BATT_HW_CACHE.update(t=0.0, v={})
    with patch.object(tools.system, "_read_battery_report", return_value=""):
        yield
    tools._BATT_HW_CACHE.update(t=0.0, v={})


def _xml(*batts):
    body = "".join(
        f"<Battery><Id>{i}</Id><Manufacturer>M{n}</Manufacturer><Chemistry>LION</Chemistry>"
        f"<DesignCapacity>{d}</DesignCapacity><FullChargeCapacity>{f}</FullChargeCapacity>"
        + (f"<CycleCount>{c}</CycleCount>" if c is not None else "") + "</Battery>"
        for n, (i, d, f, c) in enumerate(batts))
    return f'<BatteryReport xmlns="http://schemas.microsoft.com/battery/2012"><Batteries>{body}</Batteries></BatteryReport>'


def _run_hw(xml):
    with patch.object(tools.system, "_read_battery_report", return_value=xml):
        return _run(Batt(80.0, 3600, False))


def test_single_battery_health():
    b = _run_hw(_xml(("B0", 50000, 40000, 123)))
    assert b["design_capacity_mwh"] == 50000 and b["full_charge_capacity_mwh"] == 40000
    assert b["health_percent"] == 80.0 and b["wear_percent"] == 20.0
    assert b["cycle_count"] == 123 and b["chemistry"] == "LION" and b["manufacturer"] == "M0"
    assert b["percent"] == 80 and len(b["batteries"]) == 1


def test_dual_battery_aggregate():
    b = _run_hw(_xml(("A", 40000, 30000, 100), ("B", 10000, 10000, None)))
    assert b["battery_count"] == 2 and b["design_capacity_mwh"] == 50000
    assert b["full_charge_capacity_mwh"] == 40000 and b["health_percent"] == 80.0
    assert b["batteries"][0]["health_percent"] == 75.0 and b["batteries"][1]["wear_percent"] == 0.0
    assert "cycle_count" not in b["batteries"][1] and b["cycle_count"] == 100


@pytest.mark.parametrize("xml", ["", "not xml", "<BatteryReport/>"])
def test_extended_failure_degrades(xml):
    b = _run_hw(xml)
    assert b["percent"] == 80 and "health_percent" not in b


def test_report_exception_degrades():
    with patch.object(tools.system, "_read_battery_report", side_effect=OSError("boom")):
        assert _run(Batt(80.0, 3600, False))["percent"] == 80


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
