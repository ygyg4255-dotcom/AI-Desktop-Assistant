"""Startup/settings health check: actionable, bilingual (en/ar) diagnostics. Never reads or returns secret values."""
import os
from dataclasses import dataclass, asdict
from typing import Any, Dict, List, Optional

from src.config.capabilities import settings_error
from src.config.paths import get_runtime_dir
from src.config.settings import PROVIDER_ENV, get_active_provider, get_config_value, get_provider_config

# code -> (severity, English, Arabic); {p} = provider name, {path} = directory
MESSAGES = {
    "env_unreadable": ("error",
                       "The settings file (.env) cannot be read: approvals are refused and Camera, Microphone, Files and "
                       "Keyboard are OFF until it can. Close any program using it.",
                       "تعذر قراءة ملف الإعدادات (.env): الموافقات مرفوضة، والكاميرا والميكروفون والملفات ولوحة المفاتيح "
                       "متوقفة حتى تصبح قراءته ممكنة. أغلق أي برنامج يستخدمه."),
    "ai_key_missing": ("error",
                       "No API key for AI provider '{p}'. Add it in the HUD settings or in .env (see .env.example).",
                       "لا يوجد مفتاح API لمزوّد الذكاء الاصطناعي '{p}'. أضفه من إعدادات الواجهة أو في ملف .env (راجع .env.example)."),
    "ai_url_missing": ("error",
                       "AI provider '{p}' needs a base URL. Set it in the HUD settings or in .env.",
                       "المزوّد '{p}' يحتاج إلى عنوان أساسي (Base URL). اضبطه من إعدادات الواجهة أو في ملف .env."),
    "telegram_partial": ("warning",
                         "Telegram is half configured: set both TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID, or remove both.",
                         "إعداد تيليجرام ناقص: اضبط TELEGRAM_BOT_TOKEN و TELEGRAM_CHAT_ID معًا، أو احذفهما."),
    "telegram_off": ("info",
                     "Telegram is not configured (optional): remote control and phone approvals are off.",
                     "تيليجرام غير مُعدّ (اختياري): التحكم عن بُعد والموافقة من الهاتف متوقفان."),
    "gmail_off": ("info",
                  "Gmail is not set up (optional): put gmail_credentials.json in {path} and run 'python -m src.services.gmail_service'.",
                  "Gmail غير مُعدّ (اختياري): ضع gmail_credentials.json في {path} ثم شغّل 'python -m src.services.gmail_service'."),
    "data_dir_unwritable": ("error",
                            "The data folder is missing or not writable: {path}. Fix ALTRON_DATA_DIR or its permissions.",
                            "مجلد البيانات غير موجود أو غير قابل للكتابة: {path}. صحّح ALTRON_DATA_DIR أو الأذونات."),
}
LABELS = {"error": ("ERROR", "خطأ"), "warning": ("WARNING", "تحذير"), "info": ("INFO", "معلومة")}


@dataclass
class Issue:
    code: str
    severity: str
    message: str

    def to_dict(self) -> Dict[str, str]:
        return asdict(self)


def lang_from_setting(value: Optional[str] = None) -> str:
    """'ar' for Arabic (name, 'ar', or any Arabic script), else 'en'."""
    v = (get_config_value("ALTRON_LANGUAGE", default="English") if value is None else value).strip().lower()
    return "ar" if v.startswith("ar") or detect_lang(v) == "ar" else "en"


def detect_lang(text: str) -> str:
    """Language of a user prompt: Arabic if it contains Arabic letters."""
    return "ar" if any("؀" <= c <= "ۿ" for c in text or "") else "en"


def _issue(code: str, lang: str, **fmt: Any) -> Issue:
    sev, en, ar = MESSAGES[code]
    return Issue(code, sev, (ar if lang == "ar" else en).format(**fmt))


def check_config(lang: Optional[str] = None) -> List[Issue]:
    """Problems first (errors, then warnings, then info)."""
    lang = lang or lang_from_setting()
    issues: List[Issue] = []
    if settings_error():
        issues.append(_issue("env_unreadable", lang))
    prov = get_active_provider()
    cfg = get_provider_config(prov)
    if PROVIDER_ENV[prov]["key"] and not cfg["api_key"]:
        issues.append(_issue("ai_key_missing", lang, p=prov))
    if prov == "custom" and not cfg["base_url"]:
        issues.append(_issue("ai_url_missing", lang, p=prov))

    data_dir = get_runtime_dir()
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        if not os.access(data_dir, os.W_OK):
            raise OSError
    except OSError:
        issues.append(_issue("data_dir_unwritable", lang, path=str(data_dir)))

    token, chat = get_config_value("TELEGRAM_BOT_TOKEN"), get_config_value("TELEGRAM_CHAT_ID")
    if bool(token) != bool(chat):
        issues.append(_issue("telegram_partial", lang))
    elif not token:
        issues.append(_issue("telegram_off", lang))

    if not (data_dir / "gmail_credentials.json").is_file() and not (data_dir / "gmail_token.json").is_file():
        issues.append(_issue("gmail_off", lang, path=str(data_dir)))

    order = {"error": 0, "warning": 1, "info": 2}
    return sorted(issues, key=lambda i: order[i.severity])


def format_report(issues: List[Issue], lang: str = "en") -> str:
    """One line per issue, e.g. '[WARNING] ...' / '[تحذير] ...'."""
    i = 1 if lang == "ar" else 0
    return "\n".join(f"[{LABELS[x.severity][i]}] {x.message}" for x in issues)
