"""Inline credentials typed in chat are redacted in memory, SQLite, history and logs."""
import logging

import pytest

from src.agent.history import PersistentHistory
from src.agent.memory import ConversationMemory
from src.config.log import RedactingFormatter, redact_secrets
from src.storage.db import Database

SECRET = "hunter2xyz"
SAMPLES = [
    f"the wifi password is {SECRET} thanks",
    f"password={SECRET}",
    f"pass: {SECRET}",
    f"my api key: {SECRET}",
    f"token = {SECRET}",
    f'PASSWORD: "{SECRET}"',
]


@pytest.mark.parametrize("text", SAMPLES)
def test_inline_credentials_redacted(text):
    assert SECRET not in redact_secrets(text)


@pytest.mark.parametrize("text", [
    "open the password manager", "bypass: yes", "what is a token ring", "reset my password please",
])
def test_normal_text_untouched(text):
    assert redact_secrets(text) == text


def test_redaction_is_idempotent():
    once = redact_secrets("password=abc")
    assert redact_secrets(once) == once


def test_memory_redacts(tmp_path):
    mem = ConversationMemory(tmp_path / "memory.json")
    mem.add_message("user", SAMPLES[0])
    assert SECRET not in (tmp_path / "memory.json").read_text(encoding="utf-8")


def test_history_redacts(tmp_path):
    hist = PersistentHistory(tmp_path / "h.json")
    hist.append("user", SAMPLES[1])
    assert SECRET not in (tmp_path / "h.json").read_text(encoding="utf-8")


def test_sqlite_redacts(tmp_path):
    db = Database(tmp_path / "a.db")
    db.initialize()
    cid = db.create_conversation("t")
    db.add_message(cid, "user", SAMPLES[2])
    assert all(SECRET not in m.content for m in db.get_messages(cid))
    db.close()


def test_log_formatter_redacts():
    rec = logging.LogRecord("altron.x", logging.INFO, __file__, 1, "HUD command received: %r", (SAMPLES[3],), None)
    assert SECRET not in RedactingFormatter("%(message)s").format(rec)
