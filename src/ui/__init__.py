"""UI package. Legacy exports load lazily so ``src.ui.dynamic_island`` stays lightweight."""
import importlib

_LAZY = {"SystemTrayIcon": "src.ui.system_tray", "ChatWindow": "src.ui.chat_window",
         "SettingsWindow": "src.ui.settings_window"}
__all__ = list(_LAZY)


def __getattr__(name):
    if name in _LAZY:
        return getattr(importlib.import_module(_LAZY[name]), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
