"""Central logging for Ultron: console + rotating file, with secret redaction.

Usage::

    from src.config.log import get_logger
    logger = get_logger(__name__)          # -> "ultron.<module>"

The runtime entry points (main.py, ``python ui_server.py``) call
``setup_logging()`` once. Every handler it installs formats through
``RedactingFormatter``, so Telegram bot tokens, Anthropic and Groq API keys are
stripped from messages *and* tracebacks before they reach the console or
``~/.ai-desktop-assistant/ultron.log`` (audit S6/S8). Without
``setup_logging()`` (tests, library use) records propagate to the root logger
as usual, so pytest's ``caplog`` sees them.
"""
import logging
import logging.handlers
import os
import re
import sys
import threading
import traceback
from pathlib import Path
from typing import Optional

from src.config.paths import runtime_file

ROOT_LOGGER = "ultron"
LOG_FILE_NAME = "ultron.log"
LOG_FORMAT = "%(asctime)s %(levelname)-7s [%(name)s] %(message)s"
MAX_LOG_BYTES = 1_000_000
LOG_BACKUPS = 3

_BOT_TOKEN_RE = re.compile(r"bot\d{5,}:[A-Za-z0-9_-]{20,}")
_BARE_BOT_TOKEN_RE = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}")
_ANTHROPIC_KEY_RE = re.compile(r"sk-ant-[A-Za-z0-9_-]{8,}")
_OPENAI_KEY_RE = re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}")
_GOOGLE_API_KEY_RE = re.compile(r"\bAIza[A-Za-z0-9_-]{30,}")
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}")
_GROQ_KEY_RE = re.compile(r"gsk_[A-Za-z0-9_-]{8,}")

# Google OAuth: access token (ya29.), refresh token (1//), client secret (GOCSPX-)
_GOOGLE_OAUTH_RE = re.compile(r"ya29\.[A-Za-z0-9_.-]{20,}|\b1//[A-Za-z0-9_-]{20,}|GOCSPX-[A-Za-z0-9_-]{10,}")

# Inline credentials typed in chat/commands: "password=x", "wifi pass: x", "api key is x", "token=x".
_INLINE_CRED_RE = re.compile(
    r"(?i)\b((?:pass(?:word|wd|phrase)?|pwd|secret|(?:api|access|auth)[ _-]?(?:key|token)|token)\s*(?:=|:|\bis\b)\s*)"
    r"(?!<redacted)(\"[^\"\n]*\"|'[^'\n]*'|[^\s\"',;]+)")
# "the token is expired": a plain English word after "is" is prose, not a secret.
_PROSE_VALUES = frozenset({"expired", "invalid", "missing", "required", "incorrect", "wrong", "correct", "empty", "valid",
                           "set", "unset", "none", "null", "not", "stored", "saved", "revoked", "rejected", "denied",
                           "accepted", "ok", "fine", "short", "long", "weak", "strong", "hidden", "a", "an", "the",
                           "your", "my", "this", "that", "used", "needed", "ready", "enabled", "disabled"})
# Environment-style secret names (APPROVAL_PIN_HASH, GROQ_API_KEY, DB_PASSWORD), also used by the terminal gate. MAX_TOKENS is not one.
# The lookahead finds the word once, then the whole name is taken: linear on long runs.
SECRET_ENV_NAME = (r"(?<![A-Za-z0-9_])(?=[A-Z0-9_]*?(?:(?:PIN_?HASH|(?:API|ACCESS|PRIVATE|AUTH|ENCRYPTION|SIGNING)_?KEY|SECRET|PASSWORD|PASSWD"
                   r"|PASSPHRASE|CREDENTIAL|(?<=_)PWD)S?|TOKEN|(?<!BY)PASS)(?![A-Za-z0-9]))[A-Z0-9_]+(?![A-Za-z0-9_])")
_ENV_SECRET_RE = re.compile(rf"({SECRET_ENV_NAME}[\"']?\s*[=:]\s*)(?!<redacted)(\"[^\"\n]*\"|'[^'\n]*'|[^\s\"',;]+)")
# The approval PIN hash (src/security/pin.py), whole, cut short, or without its scheme.
_PIN_HASH_RE = re.compile(r"\bpbkdf2_\w+\$\d+\$[0-9a-fA-F$]*|\b[0-9a-fA-F]{32}\$[0-9a-fA-F]{64}\b")
# One line of an environment dump: NAME=value with spaces, or PowerShell's "NAME    value" table.
_ENV_DUMP_LINE_RE = re.compile(rf"(?m)^([ \t]*{SECRET_ENV_NAME}(?:=|[ \t]{{2,}}))(?!<redacted)\S.*$")
_BASIC_AUTH_RE = re.compile(r"(?i)\b(authorization\s*[:=]\s*basic\s+)[A-Za-z0-9+/=._-]{6,}")


def _env_secret(m: "re.Match") -> str:
    return m.group(0) if m.group(2).strip("\"'.").lower() in _PROSE_VALUES else m.group(1) + "<redacted>"


def _inline_cred(m: "re.Match") -> str:
    prefix, value = m.group(1), m.group(2)
    if re.search(r"(?i)\bis\s*$", prefix) and value.strip("\"'").lower() in _PROSE_VALUES:
        return m.group(0)
    return prefix + "<redacted>"

_SETUP_LOCK =threading.Lock()
_INSTALLED: list = []  # (logger, handler) pairs added by setup_logging


def redact_secrets(text: object, *tokens: Optional[str]) -> str:
    """Strip explicit secrets plus anything shaped like a bot token or API key (audit S6)."""
    out = str(text)
    for token in tokens:
        if token:
            out = out.replace(token, "<redacted>")
    out = _BOT_TOKEN_RE.sub("bot<redacted>", out)
    out = _BARE_BOT_TOKEN_RE.sub("<redacted>", out)
    out = _ANTHROPIC_KEY_RE.sub("sk-ant-<redacted>", out)
    out = _OPENAI_KEY_RE.sub("sk-<redacted>", out)
    out = _GOOGLE_API_KEY_RE.sub("AIza<redacted>", out)
    out = _GROQ_KEY_RE.sub("gsk_<redacted>", out)
    out = _BEARER_RE.sub("Bearer <redacted>", out)
    out = _GOOGLE_OAUTH_RE.sub("<redacted-google-oauth>", out)
    out = _BASIC_AUTH_RE.sub(r"\1<redacted>", out)
    out = _PIN_HASH_RE.sub("<redacted>", out)
    out = _ENV_SECRET_RE.sub(_env_secret, out)
    return _INLINE_CRED_RE.sub(_inline_cred, out)


def redact_command_output(text: str) -> str:
    """redact_secrets for shell output: also hides the live value of every secret variable the shell inherited, in any layout.

    Not for commands or prose: it hides whole lines, which could hide what a command does."""
    values = [v.strip() for name, v in os.environ.items() if re.fullmatch(SECRET_ENV_NAME, name, re.IGNORECASE)]
    live = {v for v in values if len(v) >= 6}  # shorter ones would hit ordinary text
    live |= {part for v in values for part in v.split("$") if len(part) >= 32}  # the PIN hash's salt and digest on their own
    if live:  # longest first; \s* because PowerShell wraps long values
        text = re.sub("|".join(r"\s*".join(map(re.escape, "".join(v.split()))) for v in sorted(live, key=len, reverse=True)), "<redacted>", text)
    return _ENV_DUMP_LINE_RE.sub(r"\1<redacted>", redact_secrets(text))


def crash_site(err: BaseException) -> str:
    """Type and code location of a crash: all a log may say (S6), because the message can quote mail, files or names."""
    frames = [f"{os.path.basename(f.f_code.co_filename)}:{line}" for f, line in traceback.walk_tb(err.__traceback__)]
    return f"{type(err).__name__} at {' > '.join(frames[-5:])}"


class RedactingFormatter(logging.Formatter):
    """Formatter whose whole output (message + traceback) passes through redact_secrets."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record))


def get_logger(name: str) -> logging.Logger:
    """Logger under the "ultron" namespace ("src.services.x" -> "ultron.src.services.x")."""
    if name == ROOT_LOGGER or name.startswith(ROOT_LOGGER + "."):
        return logging.getLogger(name)
    return logging.getLogger(f"{ROOT_LOGGER}.{name}")


def default_log_path() -> Path:
    return runtime_file(LOG_FILE_NAME)


def setup_logging(level: Optional[str] = None, log_file: Optional[Path] = None,
                  console: bool = True) -> Path:
    """Install console + rotating-file handlers on the "ultron" logger (idempotent).

    ``level`` defaults to $ALTRON_LOG_LEVEL or INFO. Returns the log file path.
    """
    level_name = (level or os.environ.get("ALTRON_LOG_LEVEL") or "INFO").upper()
    path = Path(log_file) if log_file else default_log_path()
    formatter = RedactingFormatter(LOG_FORMAT)

    with _SETUP_LOCK:
        _remove_installed_handlers()
        handlers = []
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fh = logging.handlers.RotatingFileHandler(
                path, maxBytes=MAX_LOG_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8", delay=True)
            handlers.append(fh)
        except OSError as err:
            sys.stderr.write(f"[Ultron] File logging disabled ({type(err).__name__})\n")
        if console and sys.stderr is not None:  # None in a windowed (console=False) exe
            stream = sys.stderr
            try:
                stream.reconfigure(errors="backslashreplace")  # emoji on legacy consoles
            except (AttributeError, ValueError):
                pass
            handlers.append(logging.StreamHandler(stream))

        root = logging.getLogger(ROOT_LOGGER)
        root.setLevel(getattr(logging, level_name, logging.INFO))
        # Werkzeug logs every HUD poll at INFO; keep only its errors, in the same sinks.
        werkzeug = logging.getLogger("werkzeug")
        werkzeug.setLevel(logging.ERROR)
        for handler in handlers:
            handler.setFormatter(formatter)
            for target in (root, werkzeug):
                target.addHandler(handler)
                _INSTALLED.append((target, handler))
    return path


def shutdown_logging() -> None:
    """Remove and close the handlers installed by setup_logging."""
    with _SETUP_LOCK:
        _remove_installed_handlers()


def _remove_installed_handlers() -> None:
    closed = set()
    for target, handler in _INSTALLED:
        target.removeHandler(handler)
        if id(handler) not in closed:
            closed.add(id(handler))
            try:
                handler.close()
            except Exception:
                logging.getLogger(__name__).debug("handler close failed", exc_info=True)
    _INSTALLED.clear()
