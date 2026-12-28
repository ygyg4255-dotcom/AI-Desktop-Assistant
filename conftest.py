"""Shared test isolation. Lives at the repo root (not tests/) so it also covers test_agent.py and
interleaved args (`pytest tests/a.py test_agent.py tests/b.py`), where a tests/conftest.py was skipped
and runs wrote test memories and pending "Shutdown PC" tasks into the owner's real data dir."""
import os
import shutil
import tempfile

import pytest

_DIR = tempfile.mkdtemp(prefix="ultron-test-")


def pytest_configure(config):
    os.environ["ALTRON_DATA_DIR"] = _DIR  # unconditional: a developer's own value may be the real dir


def pytest_unconfigure(config):
    shutil.rmtree(_DIR, ignore_errors=True)


@pytest.fixture(autouse=True)
def _isolate_screen_geometry():
    """The last-screenshot size is process-global; clear it so one test's capture never
    rescales another test's gui_click coordinates."""
    from src.agent import screen_geometry

    screen_geometry.record_screenshot(None)
    yield
    screen_geometry.record_screenshot(None)


@pytest.fixture(autouse=True)
def _no_real_screen(monkeypatch):
    """No test reads the developer's screen; one that needs a picture installs its own ImageGrab.grab."""
    from PIL import ImageGrab

    def grab(*args, **kwargs):
        raise OSError("real screen capture blocked in tests")

    monkeypatch.setattr(ImageGrab, "grab", grab)
    monkeypatch.setattr("src.agent.vision.grab_window", grab)


@pytest.fixture(autouse=True)
def _no_ambient_approval_pin(monkeypatch):
    """A developer's real APPROVAL_PIN_HASH must not change how other tests approve."""
    from src.security import pin

    monkeypatch.setattr(pin, "configured_hash", lambda: "")


@pytest.fixture(autouse=True)
def _no_ambient_user_permissions(monkeypatch, tmp_path):
    """A developer's real .env (ALTRON_ALLOW_* toggles, Telegram, mic) must not change other tests."""
    from src.config import settings

    env = tmp_path / "isolated.env"
    monkeypatch.setattr(settings, "resolve_env_path", lambda data_dir=None: env)
    settings.invalidate_config_cache()
    for name in ("camera", "microphone", "files", "keyboard"):  # an import-time .env load can leak these into os.environ
        monkeypatch.delenv(f"ALTRON_ALLOW_{name.upper()}", raising=False)
    monkeypatch.delenv("ALTRON_DAILY_BUDGET_USD", raising=False)  # a real cap would refuse the model calls tests fake


@pytest.fixture(autouse=True)
def _isolated_data_dir(monkeypatch, tmp_path):
    """Executor turns write outcome memories; keep that out of the real runtime dir (tests may override)."""
    monkeypatch.setenv("ALTRON_DATA_DIR", str(tmp_path / "ultron-data"))


@pytest.fixture(autouse=True)
def _block_real_telegram(monkeypatch):
    """No test may reach api.telegram.org with the developer's real .env credentials.

    Tests that exercise Telegram install their own fake urlopen/requests.post, which replaces this guard.
    A blocked attempt fails the test at teardown, so a leak can never pass silently.
    """
    import urllib.request

    import requests

    attempts = []
    real_urlopen, real_post = urllib.request.urlopen, requests.post

    def _is_telegram(target):
        return "api.telegram.org" in str(getattr(target, "full_url", target))

    def urlopen(target, *args, **kwargs):
        if _is_telegram(target):
            attempts.append("urlopen")
            raise RuntimeError("real Telegram call blocked in tests")
        return real_urlopen(target, *args, **kwargs)

    def post(url, *args, **kwargs):
        if _is_telegram(url):
            attempts.append("requests.post")
            raise RuntimeError("real Telegram call blocked in tests")
        return real_post(url, *args, **kwargs)

    real_request = requests.Session.request

    def session_request(self, method, url, *args, **kwargs):
        if _is_telegram(url):
            attempts.append("Session.request")
            raise RuntimeError("real Telegram call blocked in tests")
        return real_request(self, method, url, *args, **kwargs)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(requests.Session, "request", session_request)
    yield
    assert not attempts, f"test attempted a real Telegram request: {attempts}"
