"""Thread-safe conversation memory storage."""
import json
import threading
from pathlib import Path
from typing import Callable, List, Dict, Any, Optional, Union

from src.config.log import get_logger, redact_secrets
from src.config.paths import runtime_file
from src.agent.vision import scrub_image_data

logger = get_logger(__name__)

ACTIVE_WINDOW = 20  # live messages sent to the model; older turns live in conversations_archive.jsonl
MAX_SUMMARY_CHARS = 800
SUMMARY_MAX_TOKENS = 1024  # the model's thinking counts too: at 220 the summary came back cut off or empty
SUMMARY_BATCH_SIZE = 6  # overflowed messages collected before one summarizer call
_MAX_PENDING = 40       # fail-open cap so a dead summarizer cannot grow the buffer forever

_SUMMARY_PROMPT = (
    "Update the running summary of a conversation. Merge the previous summary with the new messages "
    "into 3-5 concise bullet points: key topics, decisions, file paths, unresolved tasks. No fluff. "
    "Max 700 characters. Output only the bullets."
)


def haiku_summarizer(previous: str, batch_text: str) -> str:
    """Summarize with the fast model. Raises on failure; the caller fails open."""
    from src.services.ai_client import AIClient
    from src.config.settings import DEFAULT_FAST_MODEL, get_config_value

    client = AIClient(
        api_key=get_config_value("AI_API_KEY", "ANTHROPIC_API_KEY", default=""),
        model=get_config_value("AI_FAST_MODEL", default=DEFAULT_FAST_MODEL),
        max_tokens=SUMMARY_MAX_TOKENS, timeout=20.0,
    )
    resp = client.make_tool_request({
        "max_tokens": SUMMARY_MAX_TOKENS,
        "system": _SUMMARY_PROMPT,
        "messages": [{"role": "user", "content": f"Previous summary:\n{previous or '(none)'}\n\nNew messages:\n{batch_text}"}],
    }, max_attempts=1)
    return "".join(b.get("text", "") for b in resp.get("content", []) if isinstance(b, dict))


class ConversationMemory:
    """Thread-safe short-term conversation memory storing the last N messages."""

    def __init__(self, memory_file: Optional[Union[str, Path]] = None, max_messages: int = ACTIVE_WINDOW):
        if memory_file is None:
            self._file_path = runtime_file("memory.json")
        else:
            self._file_path = Path(memory_file)

        self._max_messages = max_messages
        self._lock = threading.Lock()
        self.rolling_summary = ""
        self.summarizer: Optional[Callable[[str, str], str]] = None  # set by main.py; None = never summarize
        self._pending: List[Dict[str, str]] = []
        self._wait = 0  # messages still to come before a failed or empty summary is tried again
        self._worker: Optional[threading.Thread] = None
        self._ensure_file()

    @property
    def path(self) -> Path:
        return self._file_path

    def _ensure_file(self) -> None:
        """Ensure memory.json exists with valid JSON array."""
        with self._lock:
            if not self._file_path.exists():
                try:
                    self._file_path.parent.mkdir(parents=True, exist_ok=True)
                    self._file_path.write_text("[]", encoding="utf-8")
                except Exception:
                    logger.warning("Could not create memory file", exc_info=True)

    def _read_messages(self) -> List[Dict[str, str]]:
        """Read messages from memory.json under lock."""
        if not self._file_path.exists():
            return []
        try:
            content = self._file_path.read_text(encoding="utf-8").strip()
            if not content:
                return []
            data = json.loads(content)
            if isinstance(data, list):
                return data
            return []
        except Exception:
            logger.warning("Memory file unreadable; starting with empty memory", exc_info=True)
            return []

    def _write_messages(self, messages: List[Dict[str, str]]) -> None:
        """Write messages to memory.json under lock."""
        try:
            self._file_path.parent.mkdir(parents=True, exist_ok=True)
            trimmed = messages[-self._max_messages:]
            self._file_path.write_text(
                json.dumps(trimmed, ensure_ascii=False, indent=2),
                encoding="utf-8"
            )
        except Exception:
            logger.warning("Could not save conversation memory", exc_info=True)

    def add_message(self, role: str, content: str) -> None:
        """Append a message and trim to last max_messages."""
        if not content:
            return
        content = redact_secrets(scrub_image_data(content))  # no base64 screenshots or credentials on disk
        with self._lock:
            messages = self._read_messages()
            messages.append({"role": role, "content": content})
            overflow = messages[:-self._max_messages]
            if overflow and self.summarizer is not None:  # not kept for later: a local model's chat must stay local
                self._pending = (self._pending + overflow)[-_MAX_PENDING:]
                self._wait -= len(overflow)
            self._write_messages(messages)
            start = (
                self.summarizer is not None and len(self._pending) >= SUMMARY_BATCH_SIZE and self._wait <= 0
                and not (self._worker and self._worker.is_alive())
            )
            if start:
                self._worker = threading.Thread(target=self.compact, daemon=True, name="summary")
                self._worker.start()

    def compact(self) -> None:
        """Fold the pending overflow into rolling_summary. Fail-open: any error keeps the old summary."""
        with self._lock:
            batch, previous, summarize = list(self._pending), self.rolling_summary, self.summarizer
        if summarize is None or len(batch) < SUMMARY_BATCH_SIZE:
            return
        self._wait = SUMMARY_BATCH_SIZE
        text = "\n".join(f"{m.get('role')}: {str(m.get('content', ''))[:400]}" for m in batch)
        try:
            new = (summarize(previous, text) or "").strip()[:MAX_SUMMARY_CHARS]
        except Exception as err:
            logger.warning("Rolling summary failed; keeping previous summary: %s", redact_secrets(str(err)))
            return
        if new:
            with self._lock:
                self.rolling_summary = new
                self._pending = self._pending[len(batch):]
                self._wait = 0

    def get_recent_messages(self, limit: int = ACTIVE_WINDOW) -> List[Dict[str, str]]:
        """Retrieve recent conversation messages up to limit."""
        with self._lock:
            messages = self._read_messages()
            return messages[-limit:]

    def clear(self) -> None:
        """Clear all messages from memory.json."""
        with self._lock:
            self._write_messages([])
            self.rolling_summary = ""
            self._pending = []
