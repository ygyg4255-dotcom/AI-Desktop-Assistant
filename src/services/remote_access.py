"""Phone-remote helpers: opt-in flag, LAN IP detection and an offline QR code (pure-Python segno)."""
import socket

from src.config.settings import get_config_value


def remote_enabled() -> bool:
    return str(get_config_value("ALTRON_REMOTE_ENABLED", default="false")).strip().lower() in ("1", "true", "yes", "on")


def lan_ip() -> str:
    """Local LAN address; a UDP connect() sends no packet, it only selects the outgoing interface."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def qr_data_uri(text: str) -> str:
    import segno
    return segno.make(text, error="m").svg_data_uri(scale=6, border=2)
