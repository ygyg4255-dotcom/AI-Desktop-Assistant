"""Stage 5 stability: SQLite busy/corruption recovery, a rapid HUD+Voice+Telegram burst, and a total
internet outage while local tools keep working. No real network, no real Telegram, nothing outside tmp."""
import json
import re
import socket
import sqlite3
import threading
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

from src.agent import memory_store
from src.agent.approvals import ApprovalManager
from src.agent.executor import AgentExecutor
from src.agent.memory import ConversationMemory
from src.agent.tools import Tool, ToolCategory, ToolResult
from src.services import gmail_service, notes_service
from src.services import telegram_service as tg
from src.services.hud_status import get_hud_status
from src.services.notes_service import get_notes_service
from src.storage import db as db_mod
from src.storage.db import Database

TOKEN = "123456789:AAEhBP0av28vWbRYVqzcAbCdEfGhIjKlMnO"


@pytest.fixture(autouse=True)
def _fresh_notes(monkeypatch):
    monkeypatch.setattr(notes_service, "_service", None)  # process-wide singleton: rebuild in this test's data dir


@pytest.fixture
def open_dbs():
    """Every Database a test opens is closed afterwards (no ResourceWarning under -W error)."""
    made = []

    def make(path):
        d = Database(path)
        made.append(d)
        return d
    yield make
    for d in made:
        d.close()


# --- SQLite: corruption recovery ---------------------------------------------------------

def test_garbage_file_is_backed_up_and_recreated(tmp_path, open_dbs, caplog):
    path = tmp_path / "assistant.db"
    path.write_bytes(b"this is definitely not a sqlite database" * 50)
    d = open_dbs(path)
    d.initialize()  # must not raise: startup survives a corrupt DB
    (backup,) = list(tmp_path.glob("assistant.db.corrupt-*"))
    assert backup.read_bytes().startswith(b"this is definitely")  # the evidence is kept
    cid = d.create_conversation("fresh")
    d.add_message(cid, "user", "hello after recovery")
    assert [m.content for m in d.get_messages(cid)] == ["hello after recovery"]
    assert "corrupt" in caplog.text.lower()


def test_damaged_real_database_is_recovered(tmp_path, open_dbs):
    path = tmp_path / "assistant.db"
    first = Database(path)
    first.initialize()
    first.add_message(first.create_conversation("old"), "user", "old data")
    first.close()
    with open(path, "r+b") as fh:  # wreck the SQLite header magic
        fh.write(b"X" * 16)
    d = open_dbs(path)
    d.initialize()
    assert list(tmp_path.glob("assistant.db.corrupt-*"))
    assert d.get_tool_permission("anything") is not None  # tables exist again and answer queries


def test_failed_integrity_check_also_triggers_recovery(tmp_path, open_dbs, monkeypatch):
    path = tmp_path / "assistant.db"
    d = open_dbs(path)
    real_connect, calls = d._connect, []

    def connect(target):
        calls.append(target)
        if len(calls) == 1:  # first open: a DB that opens but fails PRAGMA integrity_check
            bad = MagicMock()
            bad.execute.return_value.fetchone.return_value = ("*** in database main ***",)
            return bad
        return real_connect(target)
    monkeypatch.setattr(d, "_connect", connect)
    path.write_bytes(b"")  # something to move aside
    d.initialize()
    assert len(calls) == 2 and d.create_conversation("ok") > 0


def test_unmovable_corrupt_file_falls_back_to_memory_db(tmp_path, open_dbs, monkeypatch, caplog):
    path = tmp_path / "assistant.db"
    path.write_bytes(b"garbage" * 100)

    def locked(self, target):
        raise PermissionError("file is in use")
    monkeypatch.setattr(Path, "replace", locked)
    d = open_dbs(path)
    d.initialize()  # still no crash
    assert d.create_conversation("in-memory") > 0 and path.read_bytes().startswith(b"garbage")
    assert "in-memory" in caplog.text


# --- SQLite: busy / locked is NOT corruption ----------------------------------------------

def _hold_exclusive_lock(path, seconds):
    ready = threading.Event()

    def hold():
        conn = sqlite3.connect(str(path), check_same_thread=False)
        try:
            conn.execute("BEGIN EXCLUSIVE")
            ready.set()
            time.sleep(seconds)
            conn.rollback()
        finally:
            conn.close()
    t = threading.Thread(target=hold)
    t.start()
    assert ready.wait(5)
    return t


def test_locked_database_waits_for_the_busy_timeout(tmp_path, open_dbs, monkeypatch):
    path = tmp_path / "assistant.db"
    seed = Database(path)
    seed.initialize()
    seed.close()
    monkeypatch.setattr(db_mod, "BUSY_TIMEOUT_S", 5)
    holder = _hold_exclusive_lock(path, 0.6)
    started = time.monotonic()
    d = open_dbs(path)
    d.initialize()  # blocks until the other connection lets go, instead of failing at once
    holder.join(5)
    assert time.monotonic() - started >= 0.4 and not list(tmp_path.glob("*.corrupt-*"))


def test_persistent_lock_raises_and_never_moves_the_database(tmp_path, open_dbs, monkeypatch):
    path = tmp_path / "assistant.db"
    seed = Database(path)
    seed.initialize()
    seed.close()
    monkeypatch.setattr(db_mod, "BUSY_TIMEOUT_S", 0.2)
    holder = _hold_exclusive_lock(path, 1.0)
    d = open_dbs(path)
    with pytest.raises(sqlite3.OperationalError):
        d.initialize()
    holder.join(5)
    assert path.exists() and not list(tmp_path.glob("*.corrupt-*"))  # a lock must not look like corruption


def test_scheduler_and_memory_store_close_their_connections(tmp_path):
    from src.services.scheduler import SchedulerService
    store = memory_store.MemoryStore(tmp_path / "m.db")
    store.add("fact", "the blue heron sleeps beside quiet water")
    assert len(store.list()) == 1
    sched = SchedulerService(tmp_path / "s.db")
    sched.add("reminder", "stretch", time.time() + 60)
    assert len(sched.list_pending()) == 1
    for p in (tmp_path / "m.db", tmp_path / "s.db"):
        p.unlink()  # Windows refuses to delete a file that still has an open connection


# --- multi-channel burst -------------------------------------------------------------------

def _tu(name, inp):
    return {"content": [{"type": "tool_use", "id": "t", "name": name, "input": inp}]}


def _text(t):
    return {"content": [{"type": "text", "text": t}]}


def test_hud_voice_telegram_burst_no_deadlock_no_state_bleed(tmp_path):
    ex = AgentExecutor(ai_client=MagicMock(), database=None, approvals=ApprovalManager(dispatch=lambda fn: fn()),
                       memory=ConversationMemory(memory_file=tmp_path / "memory.json", max_messages=500))
    ran = []

    def danger(params, approved=False):
        if not approved:
            return ToolResult(success=False, output=None, requires_permission=True, permission_message="needs approval")
        ran.append(params.get("tag"))
        return ToolResult(success=True, output={"message": "ran"})
    ex.registry.register(Tool(name="terminal_execute", description="t", category=ToolCategory.TERMINAL, parameters=[],
                              handler=danger, requires_permission=True, is_dangerous=True))

    seen, current = [], {}
    kinds = ("note", "mem", "danger", "chat")
    facts = ("zebra crossing quantum harvest", "violet lighthouse keeper tuesday", "granite orchard maple whisper",
             "copper kettle river sunrise")

    def model(payload, **kw):
        last = str(payload["messages"][-1]["content"])
        tags = re.findall(r"@@(\w+):(\d+)", last)  # memory/context blocks may quote earlier turns: take the last
        if not tags:  # tool feedback: the turn id is still this turn's (turns are serialized by the run lock)
            return _text(f"done {current['id']}")
        kind, i = tags[-1][0], int(tags[-1][1])
        current["id"] = f"{kind}:{i}"
        seen.append((current["id"], ex._origin))
        if kind == "note":
            return _tu("note_save", {"title": f"burst-{i}", "content": f"body {i}"})
        if kind == "mem":
            return _tu("remember", {"text": f"I enjoy {facts[i % 4]} stories", "kind": "fact"})
        if kind == "danger":
            return _tu("terminal_execute", {"tag": f"d{i}"})
        return _text(f"done {current['id']}")
    ex._ai_client.make_tool_request.side_effect = model

    submitted, futures, lock = {}, {}, threading.Lock()
    barrier = threading.Barrier(3)

    def channel(origin, base):
        barrier.wait(5)
        for n in range(4):
            i = base + n
            kind = kinds[n % 4]
            with lock:
                submitted[f"{kind}:{i}"] = origin
            futures[f"{kind}:{i}"] = ex.process(f"burst @@{kind}:{i}", origin=origin)

    threads = [threading.Thread(target=channel, args=(o, b)) for o, b in (("hud", 0), ("voice", 10), ("telegram", 20))]
    [t.start() for t in threads]
    [t.join(10) for t in threads]
    assert len(futures) == 12

    responses = {k: f.result(timeout=30) for k, f in futures.items()}  # a deadlock would time out here
    for key, resp in responses.items():
        if key.startswith("danger"):
            assert resp.error == "awaiting approval", key
        elif key.startswith("chat"):
            assert resp.content == f"done {key}", key  # each reply belongs to its own request
        else:
            assert resp.success and resp.tools_used, key

    assert dict(seen) == submitted  # the origin was never swapped for another channel's mid-turn

    pending = ex.approvals.list_pending()
    assert sorted(p["channel"] for p in pending) == sorted(o for k, o in submitted.items() if k.startswith("danger"))
    for p in pending:  # approve every one from the HUD, the way the approvals panel does
        assert ex.approvals.resolve(p["id"], True, "hud", p["args_hash"]).outcome == "approved"
    assert sorted(ran) == sorted(f"d{k.split(':')[1]}" for k in submitted if k.startswith("danger"))
    assert ex.approvals.list_pending() == []

    assert len(get_notes_service().note_list()) == 3  # every note write landed exactly once
    assert memory_store.get_store().list()  # tainted danger turns did not block later memory writes
    msgs = ex.memory.get_recent_messages(limit=200)
    assert sum(m["role"] == "user" for m in msgs) == 12

    final = ex._process_sync("one more @@chat:99")  # the executor is healthy afterwards
    assert final.content == "done chat:99" and get_hud_status()["phase"] == "idle"
    assert not ex._turn_tainted and not ex._turn_untrusted


# --- total internet outage ---------------------------------------------------------------

class _StopOnSleep:
    """Stands in for ``time`` inside telegram_service: the first backoff sleep stops the listener."""

    def __init__(self, listener):
        self.listener, self.calls = listener, []

    def sleep(self, secs):
        if secs in tg.SEND_RETRY_DELAYS:  # sendMessage retry waits (other thread) are not poll backoff
            return
        self.calls.append(secs)
        self.listener.stop()

    def __getattr__(self, name):
        return getattr(time, name)


def test_internet_outage_everywhere_while_local_tools_keep_working(tmp_path, monkeypatch):
    import psutil
    from src.agent import tools

    # -- the outage: HTTP, DNS, requests, Gmail
    def down(*a, **k):
        raise urllib.error.URLError("network is unreachable")

    def no_dns(*a, **k):
        raise socket.gaierror(11001, "getaddrinfo failed")

    def requests_down(*a, **k):
        raise requests.ConnectionError("network is unreachable")

    class DownGmail:
        def list_messages(self, *a, **k):
            raise OSError("network is unreachable")
    monkeypatch.setattr(urllib.request, "urlopen", down)  # also replaces the Telegram safety net: nothing leaves
    monkeypatch.setattr(socket, "getaddrinfo", no_dns)
    monkeypatch.setattr(requests, "post", requests_down)
    monkeypatch.setattr(requests.Session, "request", requests_down)
    monkeypatch.setattr(requests, "get", requests_down)
    import ddgs  # ddgs uses its own HTTP client, so the patches above do not reach it
    monkeypatch.setattr(ddgs, "DDGS", lambda *a, **k: (_ for _ in ()).throw(ddgs.exceptions.DDGSException("network is unreachable")))
    monkeypatch.setattr(gmail_service, "get_gmail_service", lambda: DownGmail())

    # -- local-tool fixtures: a fake running notepad for app_close
    class FakeProc:
        pid = 4242
        info = {"pid": 4242, "name": "notepad.exe"}
        dead = False

        def terminate(self):
            self.dead = True
    proc = FakeProc()
    monkeypatch.setattr(psutil, "process_iter", lambda attrs=None: [proc])
    monkeypatch.setattr(tools.apps, "_post_wm_close", lambda pids: None)
    monkeypatch.setattr(tools.apps, "_alive", lambda p: not p.dead)
    monkeypatch.setattr(tools.apps, "_CLOSE_GRACE", 0.1)

    ex = AgentExecutor(ai_client=MagicMock(), database=None, approvals=ApprovalManager(dispatch=lambda fn: fn()),
                       memory=ConversationMemory(memory_file=tmp_path / "memory.json"))
    script = {
        "alpha": _tu("system_info", {}),  # neutral tags: words like "close"/"info" would hit the local voice router
        "beta": _tu("note_save", {"title": "outage note", "content": "written while offline"}),
        "gamma": _tu("app_close", {"app_name": "notepad"}),
    }

    def model(payload, **kw):
        last = str(payload["messages"][-1]["content"])
        tags = re.findall(r"@@(\w+)", last)  # memory blocks may quote earlier turns: the last tag is this turn's
        return script[tags[-1]] if tags else _text("done")
    ex._ai_client.make_tool_request.side_effect = model

    listener = tg.TelegramRemoteListener(TOKEN, "1", owner_user_id="1")
    stopper = _StopOnSleep(listener)
    monkeypatch.setattr(tg, "time", stopper)

    def run_local(tag):
        return ex.process(f"local @@{tag}").result(timeout=30)

    jobs = {
        "web_search": lambda: tools.handle_web_search({"query": "python tutorials"}),
        "web_fetch": lambda: tools.handle_web_fetch({"url": "https://example.com"}),
        "gmail": lambda: tools.handle_gmail_list_messages({}, approved=True),
        "telegram_send": lambda: tg.send_telegram_message("hello", token=TOKEN, chat_id="1"),
        "telegram_poll": lambda: listener.run(),
    }
    with ThreadPoolExecutor(max_workers=8) as pool:  # everything at once, like a real outage
        net = {k: pool.submit(fn) for k, fn in jobs.items()}
        local = {t: pool.submit(run_local, t) for t in ("alpha", "beta", "gamma")}
        net_out = {k: f.result(timeout=60) for k, f in net.items()}
        local_out = {k: f.result(timeout=60) for k, f in local.items()}

    for name in ("web_search", "web_fetch", "gmail"):  # graceful tool errors, never exceptions
        res = net_out[name]
        assert isinstance(res, ToolResult) and not res.success and isinstance(res.error, str) and res.error, name
    assert net_out["telegram_send"] is False
    assert net_out["telegram_poll"] is None and listener._failures >= 1 and stopper.calls  # backed off, no crash

    assert all(r.success for r in local_out.values()), {k: (r.error, r.content) for k, r in local_out.items()}
    assert proc.dead  # app_close really closed the (fake) app
    assert [n["title"] for n in get_notes_service().note_list()] == ["outage note"]
    assert get_hud_status()["phase"] == "idle"
