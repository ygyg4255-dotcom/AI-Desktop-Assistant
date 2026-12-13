"""Android phone control over ADB: a fixed allowlist of structured actions, never a raw `adb shell` string."""
import ipaddress
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List

from src.config.log import get_logger
from src.config.paths import get_known_folder
from src.config.settings import get_config_value

logger = get_logger(__name__)

ACTIONS = ("status", "connect", "battery", "media", "push_file", "pull_file", "power_off", "reboot")
MEDIA_KEYS = {"play_pause": 85, "next": 87, "prev": 88, "volume_up": 24, "volume_down": 25, "mute": 164, "wake": 224}

_TIMEOUT = 30
_TRANSFER_TIMEOUT = 300  # shortcut: 30 s would kill any real file transfer; upgrade to progress polling if needed
_ADDR_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}:\d{1,5}$")
_REMOTE_RE = re.compile(r"^/sdcard(/[\w .()+@\-]+)*/?$")


class PhoneError(Exception):
    """Actionable, user-facing failure (never contains secrets)."""


def _adb_path() -> str:
    configured = get_config_value("ADB_PATH", default="").strip()
    found = configured if configured and os.path.isfile(configured) else shutil.which("adb")
    if not found:
        raise PhoneError("adb was not found. Install Android platform-tools and add it to PATH, "
                         "or set ADB_PATH to the full path of adb.exe.")
    return found


def _adb(args: List[str], timeout: int = _TIMEOUT) -> str:
    try:
        proc = subprocess.run([_adb_path(), *args], shell=False, capture_output=True, text=True,
                              timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise PhoneError(f"adb timed out after {timeout} s. Check the phone connection.")
    except OSError as err:
        logger.debug("adb launch failed: %s", err)
        raise PhoneError("Could not run adb.")
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if proc.returncode != 0:
        raise PhoneError(out[:300] or "adb command failed.")
    return out


def _devices() -> List[Dict[str, str]]:
    lines = _adb(["devices", "-l"]).splitlines()[1:]  # first line is the "List of devices attached" header
    return [{"serial": p[0], "state": p[1], "info": " ".join(p[2:])} for p in (ln.split() for ln in lines) if len(p) >= 2]


def _require_device() -> None:
    devices = _devices()
    if not devices:
        raise PhoneError("No phone connected. Plug it in with USB debugging on, or use action=connect with ip:port.")
    ready = [d for d in devices if d["state"] == "device"]
    if not ready:
        raise PhoneError(f"Phone is {devices[0]['state']}. Unlock it and accept the USB debugging prompt.")
    if len(ready) > 1:
        raise PhoneError("More than one phone is connected. Disconnect all but one.")


def _validate_remote(remote: str) -> str:
    remote = str(remote or "").strip()
    if not _REMOTE_RE.match(remote) or ".." in remote.split("/"):
        raise PhoneError("Phone path must be under /sdcard/ and contain no '..' or special characters.")
    return remote


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """Execute one allowlisted action. Raises PhoneError with a clear message on any refusal or failure."""
    action = str(params.get("action") or "").strip().lower()
    if action not in ACTIONS:
        raise PhoneError(f"action must be one of: {', '.join(ACTIONS)}.")

    if action == "status":
        devices = _devices()
        return {"devices": devices, "message": f"{len(devices)} device(s) listed." if devices else "No phone connected."}

    if action == "connect":
        addr = str(params.get("address") or "").strip()
        try:
            host, port = addr.rsplit(":", 1)
            ipaddress.IPv4Address(host)
            ok = bool(_ADDR_RE.match(addr)) and 1 <= int(port) <= 65535
        except ValueError:
            ok = False
        if not ok:
            raise PhoneError("address must be a plain IPv4 and port like 192.168.1.20:5555.")
        out = _adb(["connect", addr])
        if "connected to" not in out.lower() or "cannot" in out.lower() or "failed" in out.lower():
            raise PhoneError(out[:200] or "Could not connect to the phone.")
        return {"message": out}

    _require_device()

    if action == "battery":
        text = _adb(["shell", "dumpsys", "battery"])
        fields = dict(re.findall(r"^\s*([\w ]+):\s*(\S+)\s*$", text, re.M))
        if "level" not in fields:
            raise PhoneError("Could not read the battery level.")
        return {"level": int(fields["level"]), "charging": fields.get("status") in ("2", "5"),
                "plugged": any(fields.get(k) == "true" for k in ("AC powered", "USB powered", "Wireless powered"))}

    if action == "media":
        key = str(params.get("key") or "").strip().lower()
        if key not in MEDIA_KEYS:
            raise PhoneError(f"key must be one of: {', '.join(MEDIA_KEYS)}.")
        _adb(["shell", "input", "keyevent", str(MEDIA_KEYS[key])])
        return {"message": f"Phone: {key}."}

    if action == "power_off":
        _adb(["shell", "reboot", "-p"])
        return {"message": "Phone is powering off."}

    if action == "reboot":
        _adb(["reboot"])
        return {"message": "Phone is rebooting."}

    from src.agent.permissions import is_sensitive_path  # lazy: permissions imports services

    if action == "push_file":
        raw = str(params.get("local_path") or "").strip().strip('"')
        local = Path(raw)
        if not raw or is_sensitive_path(raw):
            raise PhoneError("That PC file is protected (or no path given), so it will not be sent to the phone.")
        if not local.is_file():
            raise PhoneError("Local file not found.")
        remote = _validate_remote(params.get("remote_path") or "/sdcard/Download/")
        if remote.endswith("/"):
            remote = _validate_remote(remote + local.name)
        _adb(["push", str(local), remote], _TRANSFER_TIMEOUT)
        return {"message": f"Sent {local.name} to {remote}."}

    # pull_file
    remote = _validate_remote(params.get("remote_path"))
    name = remote.rstrip("/").rsplit("/", 1)[-1]
    if name == "sdcard":
        raise PhoneError("Give a file path on the phone, not the whole storage.")
    dest = get_known_folder("downloads") / name
    if is_sensitive_path(str(dest)):
        raise PhoneError("Refusing to write there.")
    _adb(["pull", remote, str(dest)], _TRANSFER_TIMEOUT)
    return {"message": f"Saved {name} to your Downloads folder."}
