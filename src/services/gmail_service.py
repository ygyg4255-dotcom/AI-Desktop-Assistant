"""Gmail API client (OAuth desktop flow, scopes readonly + send + modify).

Every caller must be approval-gated (see ``gmail_*`` tools); this module never decides policy.
Email text is attacker-controlled, so ``read_message`` wraps it in untrusted-data markers.
Google libraries are imported lazily so the app starts without them.
"""
import base64
import json
import re
import shutil
import threading
from email.message import EmailMessage
from email.utils import parseaddr
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.config.log import get_logger
from src.config.paths import runtime_file

logger = get_logger(__name__)

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly", "https://www.googleapis.com/auth/gmail.send",
          "https://www.googleapis.com/auth/gmail.modify"]  # modify: labels + reversible trash; never permanent delete
LEGACY_DATA_DIR = Path(__file__).resolve().parents[2] / "data"  # inside the OneDrive-synced repo: migrate out
_SEALED = "dpapi:"
MAX_BODY_CHARS = 8000
MAX_RESULTS_CAP = 25
UNTRUSTED_OPEN = "<untrusted_email_content>"
UNTRUSTED_CLOSE = "</untrusted_email_content>"


class GmailError(Exception):
    """User-presentable Gmail failure (never contains tokens)."""


REAUTH_HINT = ("Gmail authorization is missing or expired. Re-authorize by running "
               "'python -m src.services.gmail_service' (needs credentials.json), then try again.")


def credentials_file() -> Path:
    return runtime_file("gmail_credentials.json")


def token_file() -> Path:
    return runtime_file("gmail_token.json")


def _seal(text: str) -> str:
    """Encrypt with Windows DPAPI (same scheme as the Wi-Fi vault): only this Windows user can decrypt."""
    import win32crypt
    blob = win32crypt.CryptProtectData(text.encode("utf-8"), "altron-gmail", None, None, None, 0)
    return _SEALED + base64.b64encode(blob).decode("ascii")


def _unseal(value: str) -> str:
    if not value.startswith(_SEALED):  # legacy plaintext token; re-sealed on the next write
        return value
    import win32crypt
    try:
        return win32crypt.CryptUnprotectData(base64.b64decode(value[len(_SEALED):]), None, None, None, 0)[1].decode("utf-8")
    except Exception as err:  # pywin32 raises pywintypes.error; not importable off Windows
        raise GmailError("The saved Gmail token could not be decrypted (wrong Windows user?). Re-authorize.") from err


def _migrate_legacy() -> None:
    """Move credentials/token out of <repo>/data into the runtime dir; the token is sealed on the way."""
    for name in ("gmail_credentials.json", "gmail_token.json"):
        old, new = LEGACY_DATA_DIR / name, runtime_file(name)
        if not old.is_file() or new.exists():
            continue
        try:
            new.parent.mkdir(parents=True, exist_ok=True)
            if name == "gmail_token.json":
                new.write_text(_seal(old.read_text(encoding="utf-8")), encoding="utf-8")
                old.unlink()
            else:
                shutil.move(str(old), str(new))
            logger.info("Moved %s out of the project folder", name)
        except Exception as err:  # a failed move must never lose the original
            logger.warning("Could not migrate %s: %s", name, err)


_reauth_needed = False  # last credential load demanded re-authorization (HUD health)


def status() -> Dict[str, bool]:
    _migrate_legacy()
    return {"credentials_present": credentials_file().is_file(), "authorized": token_file().is_file(),
            "needs_reauth": _reauth_needed}


def _credentials(interactive: bool = False):
    global _reauth_needed
    try:
        creds = _load_credentials(interactive)
    except GmailError as err:
        _reauth_needed = str(err).startswith(REAUTH_HINT)
        raise
    _reauth_needed = False
    return creds


def _load_credentials(interactive: bool = False):
    """Load the saved token, refreshing it when expired. Browser login only if ``interactive``."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    _migrate_legacy()
    token, cred_file = token_file(), credentials_file()
    creds = None
    if token.is_file():
        try:
            creds = Credentials.from_authorized_user_info(json.loads(_unseal(token.read_text(encoding="utf-8"))), SCOPES)
        except (ValueError, OSError) as err:  # corrupt/unreadable token file
            logger.warning("Gmail token unreadable: %s", type(err).__name__)
            if not interactive:
                raise GmailError(REAUTH_HINT) from None
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except Exception as err:  # RefreshError (revoked/invalid_grant) or network; never leak the trace
            logger.warning("Gmail token refresh failed: %s", type(err).__name__)
            raise GmailError(REAUTH_HINT if type(err).__name__ == "RefreshError" else
                             "Could not reach Google to refresh Gmail access. Check the internet connection and retry.") from None
    elif interactive:
        from google_auth_oauthlib.flow import InstalledAppFlow
        if not cred_file.is_file():
            raise GmailError(f"Missing {cred_file.name} in {cred_file.parent}.")
        creds = InstalledAppFlow.from_client_secrets_file(str(cred_file), SCOPES).run_local_server(port=0)
    else:
        raise GmailError(REAUTH_HINT)
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text(_seal(creds.to_json()), encoding="utf-8")
    return creds


def authorize() -> None:
    """One-time browser login; a no-op when a usable token already exists."""
    _credentials(interactive=True)


def _header(msg: Dict[str, Any], name: str) -> str:
    for h in msg.get("payload", {}).get("headers", []):
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


def _plain_text(payload: Dict[str, Any]) -> str:
    if payload.get("mimeType") == "text/plain" and payload.get("body", {}).get("data"):
        return base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", "replace")
    for part in payload.get("parts", []) or []:
        text = _plain_text(part)
        if text:
            return text
    return ""


def _clean(value: str) -> str:
    return " ".join(str(value).split())  # no CR/LF: blocks header injection


_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class GmailService:
    def __init__(self, api: Optional[Any] = None):
        self._api = api  # injected in tests
        self._lock = threading.Lock()

    def _users(self):
        with self._lock:
            if self._api is None:
                from googleapiclient.discovery import build
                self._api = build("gmail", "v1", credentials=_credentials(), cache_discovery=False)
            return self._api.users()

    def list_messages(self, query: str = "", max_results: int = 10) -> List[Dict[str, str]]:
        n = max(1, min(int(max_results), MAX_RESULTS_CAP))
        users = self._users()
        refs = users.messages().list(userId="me", q=query, maxResults=n).execute().get("messages", [])
        out = []
        for ref in refs:
            m = users.messages().get(userId="me", id=ref["id"], format="metadata",
                                     metadataHeaders=["From", "Subject", "Date"]).execute()
            out.append({"id": m["id"], "from": _header(m, "From"), "subject": _header(m, "Subject"),
                        "date": _header(m, "Date"), "snippet": m.get("snippet", "")})
        return out

    def read_message(self, message_id: str) -> Dict[str, str]:
        m = self._users().messages().get(userId="me", id=str(message_id), format="full").execute()
        body = _plain_text(m.get("payload", {})) or m.get("snippet", "") or "(empty message body)"
        truncated = len(body) > MAX_BODY_CHARS
        body = body[:MAX_BODY_CHARS] + ("\n[truncated]" if truncated else "")
        return {"id": m["id"], "from": _header(m, "From"), "to": _header(m, "To"),
                "subject": _header(m, "Subject"), "date": _header(m, "Date"),
                "body": f"{UNTRUSTED_OPEN}\n{body.replace(UNTRUSTED_CLOSE, '')}\n{UNTRUSTED_CLOSE}"}

    def send_email(self, to: str, subject: str, body: str, reply_to_message_id: Optional[str] = None) -> Dict[str, str]:
        addr = parseaddr(_clean(to))[1]
        if "@" not in addr:
            raise GmailError("Invalid recipient address.")
        msg = EmailMessage()
        msg["To"], msg["Subject"] = addr, _clean(subject)
        msg.set_content(str(body), charset="utf-8")
        send: Dict[str, Any] = {}
        if reply_to_message_id:
            orig = self._users().messages().get(userId="me", id=str(reply_to_message_id), format="metadata",
                                                metadataHeaders=["Message-ID"]).execute()
            if mid := _header(orig, "Message-ID"):
                msg["In-Reply-To"] = msg["References"] = _clean(mid)
            send["threadId"] = orig.get("threadId")
        send["raw"] = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
        res = self._users().messages().send(userId="me", body=send).execute()
        logger.info("Gmail message sent (id=%s)", res.get("id"))
        return {"id": res.get("id", ""), "to": addr}

    def _modify(self, message_id: str, add: List[str], remove: List[str]) -> Dict[str, str]:
        mid = str(message_id or "")
        if not _ID_RE.match(mid):
            raise GmailError("Invalid message id.")
        self._users().messages().modify(userId="me", id=mid, body={"addLabelIds": add, "removeLabelIds": remove}).execute()
        return {"id": mid}

    def archive(self, message_id: str) -> Dict[str, str]:
        return self._modify(message_id, [], ["INBOX"])

    def mark_read(self, message_id: str, unread: bool = False) -> Dict[str, str]:
        return self._modify(message_id, ["UNREAD"] if unread else [], [] if unread else ["UNREAD"])

    def star(self, message_id: str, starred: bool = True) -> Dict[str, str]:
        return self._modify(message_id, ["STARRED"] if starred else [], [] if starred else ["STARRED"])

    def trash(self, message_id: str) -> Dict[str, str]:
        mid = str(message_id or "")
        if not _ID_RE.match(mid):
            raise GmailError("Invalid message id.")
        self._users().messages().trash(userId="me", id=mid).execute()  # reversible; permanent delete() is never used
        return {"id": mid}


_service: Optional[GmailService] = None


def get_gmail_service() -> GmailService:
    global _service
    if _service is None:
        _service = GmailService()
    return _service


if __name__ == "__main__":
    authorize()
    print("Gmail authorized.")  # CLI helper, not runtime code
