"""Dashboard data: real sensor values (never guesses), new HUD routes, and the page/popup contract."""
import re
import sys
import time
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace

import pytest

import ui_server
from src.services import hud_status as hs
from src.services import memory_service, piper_voices
from src.ui import hud_popup

ROOT = Path(__file__).resolve().parent.parent
BASE = "http://127.0.0.1:5000"
AUTH = {"X-HUD-Token": ui_server._HUD_TOKEN}


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("ALTRON_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(hs, "STATUS_FILE", tmp_path / "status.json")
    monkeypatch.setattr(hs, "_THINKING_SINCE", None)
    monkeypatch.setattr(ui_server, "_HUD_PORT", 5000)
    hs.init_hud_status()


@pytest.fixture
def client():
    return ui_server.flask_app.test_client()


# ---- sensors --------------------------------------------------------------------------------

def test_cpu_load_is_measured_between_readings(monkeypatch):
    # psutil.cpu_percent() keeps a baseline per thread; each HUD request is a new thread, so it always said 0.
    Times = namedtuple("Times", "user system idle")
    readings = iter([Times(10, 10, 80), Times(20, 20, 100)])
    monkeypatch.setattr(hs, "_LAST_CPU", None)
    monkeypatch.setattr(hs.psutil, "cpu_times", lambda: next(readings))
    monkeypatch.setattr(hs.psutil, "cpu_percent", lambda interval=None: 1.0)
    hs._cpu_percent()
    assert hs._cpu_percent() == 50.0  # 20 busy of 40 elapsed


def test_missing_sensors_are_none_not_a_guess(monkeypatch):
    monkeypatch.setattr(hs, "_METRICS_CACHE", {})
    monkeypatch.setattr(hs, "_windows_sensors", lambda: {"gpu_percent": None, "cpu_temp": None})
    monkeypatch.setattr(hs.psutil, "sensors_temperatures", lambda: {}, raising=False)
    metrics = hs.get_system_metrics()
    assert metrics["cpu_temp"] is None and metrics["gpu_percent"] is None


def test_gpu_load_is_the_busiest_engine_across_processes(monkeypatch):
    values = {"gpu": {"pid_1_luid_A_eng_0": 30.0, "pid_2_luid_A_eng_0": 25.0, "pid_1_luid_A_eng_1": 40.0}, "thermal": {"TZ": 323.15}}
    fake = SimpleNamespace(PDH_FMT_DOUBLE=0, error=OSError, OpenQuery=lambda: "q", CollectQueryData=lambda q: None,
                           AddEnglishCounter=lambda q, path: "gpu" if "GPU" in path else "thermal",
                           GetFormattedCounterArray=lambda counter, fmt: values[counter])
    monkeypatch.setitem(sys.modules, "win32pdh", fake)
    monkeypatch.setattr(hs, "_PDH", None)
    assert hs._windows_sensors() == {"gpu_percent": 55.0, "cpu_temp": 50.0}


def test_network_speed_needs_two_readings(monkeypatch):
    counters = iter([SimpleNamespace(bytes_sent=0, bytes_recv=0), SimpleNamespace(bytes_sent=1_000_000, bytes_recv=2_000_000)])
    clock = iter([100.0, 102.0])
    monkeypatch.setattr(hs, "_LAST_NET", None)
    monkeypatch.setattr(hs.psutil, "net_io_counters", lambda: next(counters))
    monkeypatch.setattr(hs.time, "monotonic", lambda: next(clock))
    assert hs._net_mbps() == {"net_up_mbps": None, "net_down_mbps": None}
    assert hs._net_mbps() == {"net_up_mbps": 4.0, "net_down_mbps": 8.0}


def test_mic_level_expires():
    hs.set_mic_level(0.2)
    assert hs.get_mic_level() == 0.2
    hs._MIC_LEVEL = (0.2, time.monotonic() - 1)  # muted or paused: no new frames
    assert hs.get_mic_level() == 0.0


# ---- status ---------------------------------------------------------------------------------

def test_each_log_entry_keeps_its_own_time():
    for i in range(60):
        hs.update_hud_status(log_entry=f"User: {i}")
    status = hs.get_hud_status()
    assert len(status["log_times"]) == len(status["logs"]) == 50 and re.fullmatch(r"\d\d:\d\d", status["log_times"][0])
    hs.clear_hud_logs()
    assert hs.get_hud_status()["log_times"] == []


def test_response_time_runs_from_request_to_first_answer():
    hs.update_hud_status(log_entry="Ultron: hello")  # nothing was asked
    assert "response_s" not in hs.get_hud_status()
    hs.update_hud_status(state="Thinking", log_entry="User: hi")
    hs._THINKING_SINCE -= 2
    hs.push_hud_toast("Reminder: stand up")  # not the answer
    assert "response_s" not in hs.get_hud_status()
    hs.update_hud_status(state="Idle", log_entry="Ultron: hello")
    assert hs.get_hud_status()["response_s"] == 2.0
    hs.update_hud_status(state="Thinking")
    hs.update_hud_status(state="Idle")  # failed without an answer: the last real value stays
    assert hs.get_hud_status()["response_s"] == 2.0 and hs._THINKING_SINCE is None


def test_voice_label_names_the_voice_in_use(tmp_path, monkeypatch):
    monkeypatch.setattr(piper_voices, "get_config_value", lambda key: "")
    monkeypatch.setattr(piper_voices, "default_voices_dir", lambda: tmp_path)
    assert piper_voices.voice_label("ar") == piper_voices.EDGE_VOICES["ar"]
    (tmp_path / f"{piper_voices.EN_VOICE}.onnx").write_text("x")
    assert piper_voices.voice_label("en") == piper_voices.EN_VOICE


# ---- routes ---------------------------------------------------------------------------------

@pytest.mark.parametrize("method,path", [("get", "/history"), ("get", "/level"), ("post", "/listen")])
def test_new_routes_need_the_token_and_loopback(client, method, path):
    call = getattr(client, method)
    assert call(path, base_url=BASE).status_code == 401
    assert call(path, base_url=BASE, headers=AUTH, environ_base={"REMOTE_ADDR": "192.168.1.9"}).status_code == 403


def test_listen_fires_the_hotkey_hook_and_is_json_only(client, monkeypatch):
    fired = []
    monkeypatch.setitem(ui_server._SETTINGS_HOOKS, "listen", lambda: fired.append(1))
    assert client.post("/listen", base_url=BASE, headers=AUTH, data="x").status_code == 415 and not fired
    assert client.post("/listen", base_url=BASE, headers=AUTH, json={}).status_code == 200 and fired == [1]
    assert 'set_settings_hook("listen", _on_hotkey)' in (ROOT / "main.py").read_text(encoding="utf-8")


def test_history_filters_by_date_and_words(client):
    archive = memory_service._path(None)
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.write_text('{"ts": "2020-01-01 10:00:00", "role": "user", "text": "old trip"}\n', encoding="utf-8")
    memory_service.append_turn("user", "book a trip")
    memory_service.append_turn("assistant", "done")

    def texts(query):
        return [t["text"] for t in client.get("/history" + query, base_url=BASE, headers=AUTH).get_json()["turns"]]
    assert texts("?range=archive") == ["done", "book a trip", "old trip"]
    assert texts("?range=today") == texts("?range=week") == ["done", "book a trip"]
    assert texts("?range=archive&q=TRIP") == ["book a trip", "old trip"]


# ---- page and popup -------------------------------------------------------------------------

def test_every_element_the_scripts_use_exists():
    html = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
    ids = re.findall(r'\bid="([^"]+)"', html)
    assert len(ids) == len(set(ids))
    js = "".join((ROOT / "ui" / name).read_text(encoding="utf-8") for name in ("app.js", "core.js"))
    used = set(re.findall(r"(?:getElementById|byId|sysEl|pinEl|setText)\('([\w-]+)'[),]", js))
    assert used and used <= set(ids), used - set(ids)


def test_a_decided_approval_forces_a_redraw():
    # '' is also the signature of an empty list, so resetting to it left the last card on screen.
    js = (ROOT / "ui" / "app.js").read_text(encoding="utf-8")
    assert "lastApprovalsSignature = ''" not in js and js.count("lastApprovalsSignature = null") == 5


def test_hiding_and_showing_the_popup_reaches_the_page(monkeypatch):
    # WebView2 keeps document.hidden false while its window is hidden, so the 3D core never paused.
    scripts = []
    core = SimpleNamespace(ExecuteScriptAsync=scripts.append)
    form = SimpleNamespace(BeginInvoke=lambda action: action(), browser=SimpleNamespace(webview=SimpleNamespace(CoreWebView2=core)))
    monkeypatch.setitem(sys.modules, "System", SimpleNamespace(Action=lambda f: f))
    api = hud_popup._Api()
    api.window = SimpleNamespace(native=form, hide=lambda: None)
    hud_popup.hide(api)
    hud_popup.tell_page(api, hidden=False)
    assert "ultronHidden = true" in scripts[0] and "ultronHidden = false" in scripts[1]
    for name in ("app.js", "core.js"):
        assert "window.ultronHidden" in (ROOT / "ui" / name).read_text(encoding="utf-8")
