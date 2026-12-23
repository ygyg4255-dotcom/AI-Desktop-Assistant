"""Application settings and configuration (Anthropic Claude only).

Config precedence (the only order used anywhere in Ultron; see get_config_value):
    1. the .env file at resolve_env_path()
    2. the process environment
    3. the built-in default
Explicit function arguments (e.g. a token passed to send_telegram_message) always
win over all three.
"""
import os
import sys
import json
import threading
import time
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional, Dict, Any
from dotenv import load_dotenv

from src.config.log import get_logger
from src.config.paths import get_runtime_dir
from src.config.version import __version__

logger = get_logger(__name__)

load_dotenv(override=True)

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

# The API key is only ever sent here. Deliberately not configurable (audit S2).
ANTHROPIC_API_URL = "https://api.anthropic.com"
DEFAULT_MODEL = "claude-sonnet-5-5"
DEFAULT_FAST_MODEL = "claude-haiku-5-5"

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


# Cached active config for the HUD /status poll (invalidated by save_ai_config or .env mtime).
_CONFIG_LOCK = threading.Lock()
_CONFIG_VERSION = 0
_CONFIG_CACHE: Dict[str, Any] = {"stamp": None, "env_path": None, "value": None}


def _env_stamp(env_path: Optional[Path]) -> Any:
    try:
        st = env_path.stat() if env_path else None
        return (st.st_mtime_ns, st.st_size) if st else None
    except OSError:
        return None


def invalidate_config_cache() -> None:
    global _CONFIG_VERSION
    with _CONFIG_LOCK:
        _CONFIG_VERSION += 1
    with _ENV_LOCK:
        _ENV_CACHE.update(path=None, stamp=None, vars={}, failed=None)


def resolve_env_path(data_dir: Optional[Path] = None) -> Path:
    """The single .env location shared by every reader and writer.

    Source checkout: <project root>/.env. Frozen build: <data dir>/.env (always writable, even when
    the exe sits in Program Files); a legacy .env next to the exe is used only while no data-dir one exists.
    """
    if getattr(sys, "frozen", False):
        data_dir = data_dir or get_runtime_dir()
        data_env = data_dir / ".env"
        exe_env = Path(sys.executable).parent / ".env"
        if exe_env.exists() and not data_env.exists():
            return exe_env
        try:
            data_dir.mkdir(parents=True, exist_ok=True)
        except OSError as err:
            logger.warning("Could not create %s: %s", data_dir, type(err).__name__)
        return data_env
    return _PROJECT_ROOT / ".env"


# Parsed .env cache keyed on (path, mtime, size) so hot paths (Telegram sends,
# HUD polls) do not re-read the file on every call.
_ENV_LOCK = threading.Lock()
_ENV_CACHE: Dict[str, Any] = {"path": None, "stamp": None, "vars": {}, "failed": None}


def _load_env_retrying(path: Path, delays) -> Dict[str, str]:
    """load_env_file, waiting out the instant in which os.replace (a settings save, OneDrive) blocks readers."""
    for delay in delays:
        try:
            return load_env_file(path)
        except PermissionError:
            time.sleep(delay)
    return load_env_file(path)


def read_env_vars(env_path: Optional[Path] = None, strict: bool = False) -> Dict[str, str]:
    """Parsed key/values of the .env file (empty dict if it is missing or unreadable).

    ``strict`` raises instead when the file exists but cannot be read. A failed read is never cached.
    """
    path = Path(env_path) if env_path is not None else resolve_env_path()
    stamp = _env_stamp(path)
    with _ENV_LOCK:
        if stamp is not None and _ENV_CACHE["path"] == path and _ENV_CACHE["stamp"] == stamp:
            return dict(_ENV_CACHE["vars"])
        known_bad = _ENV_CACHE["failed"] == (path, stamp)
    try:
        values = _load_env_retrying(path, () if known_bad else (0.02, 0.05, 0.1))  # a lasting failure is not waited on again
    except (OSError, UnicodeDecodeError) as err:
        with _ENV_LOCK:
            repeated = _ENV_CACHE["failed"] == (path, stamp)
            _ENV_CACHE["failed"] = (path, stamp)
        if not repeated:  # the HUD polls: one warning per failure, not one per call
            logger.warning("Could not read %s (%s): approvals are refused and camera, microphone, files and keyboard "
                           "are OFF until it is readable", path.name, type(err).__name__)
        if strict:
            raise
        return {}
    with _ENV_LOCK:
        _ENV_CACHE.update(path=path, stamp=stamp, vars=dict(values), failed=None)
    return values


def get_config_value(*keys: str, default: str = "", env_path: Optional[Path] = None, strict: bool = False) -> str:
    """Canonical config lookup: .env file, then process environment, then default.

    Within each source the keys are tried in order (aliases such as
    "AI_API_KEY", "ANTHROPIC_API_KEY") and the first non-empty value wins.
    ``strict`` raises when .env exists but cannot be read (see read_env_vars).
    """
    file_vars = read_env_vars(env_path, strict)
    for source in (file_vars, os.environ):
        for key in keys:
            value = source.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
    return default


def get_active_config_dict() -> Dict[str, Any]:
    """Masked active config; re-reads .env only when it changed or was just saved."""
    with _CONFIG_LOCK:
        c = _CONFIG_CACHE
        if (c["value"] is not None
                and c["stamp"] == (_CONFIG_VERSION, _env_stamp(c["env_path"]))):
            return dict(c["value"])
        version = _CONFIG_VERSION
        s = Settings()
        value = s.get_config_dict()
        if _ENV_CACHE["failed"] is None:  # defaults from an unreadable .env must not stick
            c.update(stamp=(version, _env_stamp(s.env_path)), env_path=s.env_path, value=value)
        return dict(value)


def _unquote_env_value(value: str) -> str:
    """Strip whitespace and one pair of matching surrounding quotes from a .env value."""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _format_env_value(value: str) -> str:
    """Quote a value for .env when it would not round-trip unquoted."""
    value = str(value)
    if value and (value != value.strip() or any(c in value for c in " #\"'")):
        # load_env_file only strips one matching pair (no escapes), so pick a quote
        # character the value does not contain.
        if '"' not in value:
            return f'"{value}"'
        if "'" not in value:
            return f"'{value}'"
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            raise ValueError("value mixes quote kinds and would be corrupted on reload")  # N-15
    return value


def load_env_file(env_path: Path) -> dict:
    """Load environment variables from .env file (empty if missing; any other read error is raised)."""
    env_vars = {}
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    env_vars[key.strip()] = _unquote_env_value(value)
    except FileNotFoundError:
        return {}
    return env_vars


def is_masked_key(key: str) -> bool:
    """Check if API key is a masked placeholder and should not overwrite existing secret."""
    if not key or not str(key).strip():
        return True
    s = str(key).strip()
    return "•" in s or "*" in s or s == "••••••••" or (len(s) > 4 and "••" in s)


def update_env_file(updates: Dict[str, Optional[str]], env_path: Optional[Path] = None) -> None:
    """Persist ``updates`` to .env (atomically) and os.environ; a value of None removes that key."""
    for k, v in updates.items():
        if any(c in str(v or "") + k for c in "\r\n"):
            raise ValueError(f"Line breaks are not allowed in .env values ({k})")
    if env_path is None:
        env_path = resolve_env_path()
    lines = []
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except FileNotFoundError:
        logger.debug("%s does not exist yet; creating it", env_path.name)
    except Exception as err:
        # Rebuilding from scratch would drop unrelated settings, so refuse to overwrite.
        logger.error("Could not read %s: %s", env_path.name, type(err).__name__)
        raise

    keys_written = set()
    new_lines = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k, _ = stripped.split("=", 1)
            k = k.strip()
            if k in updates:
                keys_written.add(k)
                if updates[k] is not None:
                    new_lines.append(f"{k}={_format_env_value(updates[k])}\n")
                continue
        new_lines.append(line)

    for k, v in updates.items():
        if k not in keys_written and v is not None:
            new_lines.append(f"{k}={_format_env_value(v)}\n")

    # Named .env.*: gitignored and a sensitive path, like the file itself. Unique per thread: the HUD server is threaded.
    tmp = env_path.with_name(f"{env_path.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    try:
        env_path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(new_lines)
            f.flush()
            os.fsync(f.fileno())
        for delay in (0.05, 0.1, 0.2, 0.4, None):
            try:
                os.replace(tmp, env_path)
                break
            except PermissionError:  # Windows refuses while anyone (OneDrive, another thread) has the file open
                if delay is None:
                    raise
                time.sleep(delay)
    except Exception as err:
        # Never include values (they may hold the API key) in the message.
        logger.error("Failed to write %s: %s", env_path.name, type(err).__name__)
        try:
            tmp.unlink(missing_ok=True)
        except OSError as cleanup_err:
            logger.warning("Could not remove %s: %s", tmp.name, type(cleanup_err).__name__)
        raise

    for k, v in updates.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = str(v)
    invalidate_config_cache()



# Per-provider .env names, so switching providers never overwrites another provider's saved values.
# First name wins when reading; all names are written together.
PROVIDER_ENV: Dict[str, Dict[str, Any]] = {
    "anthropic": {"key": ("AI_API_KEY", "ANTHROPIC_API_KEY"), "model": ("AI_MODEL", "ANTHROPIC_MODEL"), "url": None},
    "openai": {"key": ("OPENAI_API_KEY",), "model": ("OPENAI_MODEL",), "url": None},
    "gemini": {"key": ("GEMINI_API_KEY",), "model": ("GEMINI_MODEL",), "url": None},
    "ollama": {"key": (), "model": ("OLLAMA_MODEL",), "url": "OLLAMA_BASE_URL"},
    "custom": {"key": ("CUSTOM_API_KEY",), "model": ("CUSTOM_MODEL",), "url": "CUSTOM_BASE_URL"},
}
PROVIDER_DEFAULT_MODEL = {"anthropic": DEFAULT_MODEL, "openai": "gpt-4o-mini", "gemini": "gemini-2.5-flash",
                          "ollama": "qwen2.5-coder:3b", "custom": ""}
PROVIDER_DEFAULT_URL = {"ollama": "http://127.0.0.1:11434"}


def get_active_provider(env_path: Optional[Path] = None) -> str:
    p = get_config_value("AI_PROVIDER", default="anthropic", env_path=env_path).strip().lower()
    return p if p in PROVIDER_ENV else "anthropic"


def get_provider_config(provider: str, env_path: Optional[Path] = None) -> Dict[str, str]:
    """Model / API key / base URL saved for one provider (defaults filled in)."""
    e = PROVIDER_ENV[provider]
    return {
        "model": get_config_value(*e["model"], default=PROVIDER_DEFAULT_MODEL[provider], env_path=env_path),
        "api_key": get_config_value(*e["key"], env_path=env_path) if e["key"] else "",
        "base_url": get_config_value(e["url"], default=PROVIDER_DEFAULT_URL.get(provider, ""), env_path=env_path) if e["url"] else "",
    }


def save_ai_config(
    model: str,
    api_key: str,
    language: str = "English",
    env_path: Optional[Path] = None,
    provider: Optional[str] = None,
    base_url: Optional[str] = None,
) -> Dict[str, str]:
    """Persist one provider's model / API key / base URL plus language to .env and the process environment.

    ``provider`` None keeps the active provider untouched and edits the Anthropic entries
    (legacy callers); otherwise AI_PROVIDER is switched. Other providers' values are never touched.
    """
    for value in (model, api_key, language, provider or "", base_url or ""):
        if "\r" in str(value) or "\n" in str(value):
            raise ValueError("config values must not contain line breaks")
    if provider is not None and provider not in PROVIDER_ENV:
        raise ValueError(f"unknown provider: {provider}")

    if env_path is None:
        env_path = resolve_env_path()

    prov = provider or "anthropic"
    e = PROVIDER_ENV[prov]
    model = model.strip() or PROVIDER_DEFAULT_MODEL[prov] or None  # blank removes the key -> provider default
    updates: Dict[str, Optional[str]] = {n: model for n in e["model"]}
    updates["ALTRON_LANGUAGE"] = language.strip()
    if provider is not None:
        updates["AI_PROVIDER"] = provider
    if not is_masked_key(api_key):
        updates.update({n: api_key.strip() for n in e["key"]})
    if e["url"] and base_url is not None:
        updates[e["url"]] = base_url.strip() or None

    update_env_file(updates, env_path)
    return updates


@dataclass
class Settings:
    """Application settings loaded from configuration."""

    app_name: str = "Altron"
    app_version: str = __version__
    app_author: str = "Altron"

    # Paths
    data_dir: Path = field(default_factory=get_runtime_dir)
    db_path: Path = field(init=False)
    config_path: Path = field(init=False)
    env_path: Path = field(init=False)

    # Window settings
    window_width: int = 600
    window_height: int = 700

    # Claude settings (endpoint is fixed: see ANTHROPIC_API_URL)
    ai_model: str = DEFAULT_MODEL
    ai_fast_model: str = DEFAULT_FAST_MODEL
    ai_api_key: str = ""
    ultron_language: str = "English"

    # Legacy aliases
    anthropic_api_key: str = ""
    anthropic_model: str = DEFAULT_MODEL
    max_tokens: int = 4096
    request_timeout: float = 120.0

    # Telegram remote credentials
    telegram_bot_token: str = TELEGRAM_BOT_TOKEN
    telegram_chat_id: str = TELEGRAM_CHAT_ID

    # Optional Groq key, used ONLY for Whisper speech-to-text (never for chat).
    groq_api_key: str = ""

    # Optional microphone override: input device index or name fragment ("" = auto).
    ultron_mic_device: str = ""

    # Startup settings
    start_with_windows: bool = False
    show_window_on_start: bool = False

    # Voice & UI behavior settings
    enable_tts: bool = True
    dynamic_notch: bool = True

    def __post_init__(self):
        """Initialize derived paths and load environment."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "assistant.db"
        self.config_path = self.data_dir / "config.json"

        self.env_path = resolve_env_path(self.data_dir)
        self.load_environment()

    def load_environment(self):
        """Resolve every setting through get_config_value (.env > environment > default)."""
        def cfg(*keys: str, default: str = "") -> str:
            return get_config_value(*keys, default=default, env_path=self.env_path)

        model = cfg("AI_MODEL", "ANTHROPIC_MODEL", default=DEFAULT_MODEL)
        # "serve" was the old OmniRoute proxy placeholder, not a Claude model.
        self.ai_model = DEFAULT_MODEL if model == "serve" else model
        self.ai_fast_model = cfg("AI_FAST_MODEL", default=DEFAULT_FAST_MODEL)
        self.ai_api_key = cfg("AI_API_KEY", "ANTHROPIC_API_KEY")
        self.ultron_language = cfg("ALTRON_LANGUAGE", default="English")

        # Legacy backward-compatibility mapping
        self.anthropic_api_key = self.ai_api_key
        self.anthropic_model = self.ai_model

        self.telegram_bot_token = cfg("TELEGRAM_BOT_TOKEN")
        self.telegram_chat_id = cfg("TELEGRAM_CHAT_ID")
        self.groq_api_key = cfg("GROQ_API_KEY")
        self.approval_pin_hash = cfg("APPROVAL_PIN_HASH")
        self.ultron_mic_device = cfg("ALTRON_MIC_DEVICE")
        # Keep the webcam warm in RAM for instant capture (frames never leave the machine
        # unless the user asks Ultron to look). Missing camera/cv2 degrades to a warning.
        self.camera_autostart = str(
            cfg("ALTRON_CAMERA_AUTOSTART", default="true") or "true"
        ).strip().lower() not in ("0", "false", "no", "off")
        # TTS post-processing: "ultron" (subtle metallic comb + warmth) or "none".
        self.voice_fx = "none" if str(
            cfg("ALTRON_VOICE_FX", default="ultron") or "ultron"
        ).strip().lower() in ("none", "off", "false", "0", "no") else "ultron"
        # Legacy readers (src/agent/tools/) still look at os.environ.
        if self.telegram_bot_token:
            os.environ["TELEGRAM_BOT_TOKEN"] = self.telegram_bot_token
        if self.telegram_chat_id:
            os.environ["TELEGRAM_CHAT_ID"] = self.telegram_chat_id

    # Read-only compatibility aliases for callers outside this module
    # (main.py, ui_server.py). Writes are ignored.
    @property
    def ai_provider(self) -> str:
        return "anthropic"

    @property
    def ai_base_url(self) -> str:
        return ANTHROPIC_API_URL

    @ai_base_url.setter
    def ai_base_url(self, _value: str) -> None:
        pass

    @property
    def anthropic_base_url(self) -> str:
        return ANTHROPIC_API_URL

    @anthropic_base_url.setter
    def anthropic_base_url(self, _value: str) -> None:
        pass

    def get_config_dict(self) -> Dict[str, Any]:
        """Masked dictionary of the active provider's config, plus a summary of every provider."""
        provs = {}
        for p in PROVIDER_ENV:
            c = get_provider_config(p, self.env_path)
            provs[p] = {"model": c["model"], "has_api_key": bool(c["api_key"]), "base_url": c["base_url"]}
        active = get_active_provider(self.env_path)
        key = get_provider_config(active, self.env_path)["api_key"]
        masked_key = ""
        if key:
            masked_key = f"{key[:4]}••••••••{key[-4:]}" if len(key) > 8 else "••••••••"
        return {
            "provider": active,
            "model": provs[active]["model"],
            "api_key": masked_key,
            "has_api_key": bool(key),
            "base_url": provs[active]["base_url"],
            "providers": provs,
            "language": self.ultron_language,
            "pin_enabled": bool(self.approval_pin_hash),  # never the hash itself
        }
