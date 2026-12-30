"""Agent tools package. Re-exports every name the old src/agent/tools.py module exposed."""
from src.agent.tools.base import (  # noqa: F401
    Tool,
    ToolCategory,
    ToolParameter,
    ToolResult,
    _as_bool,
    _has_control_chars,
    _tool_error,
    logger,
    strip_internal_keys,
)
from src.agent.tools.files import (  # noqa: F401
    FILE_SEARCH_MAX_DEPTH,
    FILE_SEARCH_TIMEOUT_S,
    _RESTORE_PS,
    _recycle,
    _verify_file,
    handle_code_edit,
    handle_file_copy,
    handle_file_delete,
    handle_file_list,
    handle_file_move,
    handle_file_open,
    handle_file_read,
    handle_file_restore,
    handle_file_search,
    handle_file_write,
    handle_terminal_command,
    resolve_user_path,
)
from src.agent.tools.apps import (  # noqa: F401
    APP_NAME_ALIASES,
    APP_URI_MAP,
    _APPID_SAFE,
    _CLOSE_GRACE,
    _LOCATE_PROMPT,
    _PROCESS_NAMES,
    _alive,
    _lookup_start_app,
    _open_start_app,
    _open_windows_app,
    _post_wm_close,
    _process_name,
    _steam_click,
    _steam_locate_add_to_cart,
    _steam_open_uri,
    _steam_scroll_down,
    handle_app_close,
    handle_app_open,
    handle_workspace_routine,
    handle_browser_open,
    handle_claude_code_run,
    handle_steam_add_to_cart,
    handle_steam_launch_game,
    handle_steam_library,
    handle_steam_list_installed,
    handle_steam_open_store_page,
    handle_steam_search_store,
)
from src.agent.tools.system import (  # noqa: F401
    POWER_ACTIONS,
    POWER_MAX_DELAY_MINUTES,
    _BATT_HW_CACHE,
    _battery_hw,
    _battery_info,
    _copy_secret_to_clipboard,
    _lock_workstation,
    _parse_battery_report,
    _read_battery_report,
    _run_system_command,
    _start_sleep,
    handle_cancel_battery_alert,
    handle_list_battery_alerts,
    handle_set_battery_alert,
    handle_lockdown_mode,
    handle_phone_control,
    handle_load_tool_pack,
    handle_network_control,
    handle_power_control,
    handle_process_list,
    handle_remember,
    handle_system_control,
    handle_system_info,
    handle_usage_summary,
)
from src.agent.tools.desktop import (  # noqa: F401
    GUI_MAX_HOTKEY_KEYS,
    GUI_MAX_SCROLL,
    GUI_MAX_TYPE_CHARS,
    _CLIPBOARD_HISTORY,
    _CREDENTIAL_WINDOW,
    _GUI_BUTTONS,
    _GUI_KEY_ALIASES,
    _GUI_KEY_NAMES,
    _GUI_PUNCT,
    _clipboard_api,
    _foreground_window_title,
    _get_clipboard_unicode,
    _load_pyautogui,
    _move_application_window,
    _open_clipboard,
    _record_clipboard_history,
    _run_gui,
    _set_clipboard_unicode,
    _simulate_keybd,
    _swap_split_windows,
    _visible_windows,
    _with_foreground,
    find_matching_window,
    handle_clipboard_manager,
    handle_desktop_icon_position,
    handle_gui_click,
    handle_gui_hotkey,
    handle_gui_scroll,
    handle_gui_type,
    handle_move_application_window,
    handle_window_close,
    handle_window_control,
)
from src.agent.tools.web import (  # noqa: F401
    handle_research,
    WEB_FETCH_MAX_BYTES,
    WEB_PAGE_MAX_BYTES,
    WEB_URL_MAX_CHARS,
    _CheckedRedirectHandler,
    _PublicHTTPConnection,
    _PublicHTTPHandler,
    _PublicHTTPSConnection,
    _PublicHTTPSHandler,
    _WEB_FETCH_MAX_REDIRECTS,
    _browser_call,
    _build_public_opener,
    _check_fetch_url,
    _connect_public,
    _ip_is_public,
    _open_url_cdp_first,
    _public_get_text,
    _resolve_public,
    _validate_web_url,
    handle_browser_close_tab,
    handle_browser_list_tabs,
    handle_browser_open_url,
    handle_browser_read_page,
    handle_browser_switch_tab,
    handle_browser_video_control,
    handle_open_url,
    handle_web_fetch,
    handle_web_search,
)
from src.agent.tools.media import (  # noqa: F401
    DAILY_MAX_QUERY_CHARS,
    _MEDIA_LABELS,
    _camera_compare_result,
    extract_youtube_video_id,
    fetch_youtube_transcript_text,
    handle_camera_send_to_telegram,
    handle_camera_start,
    handle_camera_stop,
    handle_capture_and_inspect_screen,
    handle_capture_camera,
    handle_media_control,
    handle_play_music,
    handle_youtube_play,
    handle_youtube_play_and_summarize,
)
from src.agent.tools.comms import (  # noqa: F401
    _find_contact_element_uia,
    _focus_whatsapp_window,
    _gmail_call,
    _is_phone_number,
    _mouse_click,
    _normalize_moroccan_phone,
    _open_whatsapp_chat,
    _telegram_credentials,
    handle_create_and_send_pdf,
    handle_gmail_archive,
    handle_gmail_list_messages,
    handle_gmail_mark_read,
    handle_gmail_read_message,
    handle_gmail_send_email,
    handle_gmail_star,
    handle_gmail_trash,
    handle_send_to_telegram,
    handle_telegram_send_file,
    handle_whatsapp_read,
    handle_whatsapp_send,
    whatsapp_read,
)
from src.agent.tools.productivity import (  # noqa: F401
    _schedule_gate,
    handle_cancel_reminder,
    handle_cancel_scheduled_task,
    handle_list_reminders,
    handle_list_scheduled_tasks,
    handle_note_list,
    handle_note_read,
    handle_note_save,
    handle_schedule_task,
    handle_set_reminder,
    handle_todo_add,
    handle_todo_complete,
    handle_todo_delete,
    handle_todo_list,
    run_scheduled_action,
)
from src.agent.tools.automation import (  # noqa: F401
    build_rule,
    handle_create_rule,
    handle_delete_rule,
    handle_list_rules,
    handle_start_watch,
    handle_toggle_rule,
    rule_action_gate,
    run_rule_action,
)
from src.agent.tools.artcraft import (  # noqa: F401
    _artcraft_call,
    _open_flag,
    handle_deckcraft_create,
    handle_deckcraft_edit,
    handle_deckcraft_read,
    handle_gridcraft_create,
    handle_gridcraft_edit,
    handle_gridcraft_read,
    handle_pdfcraft_merge,
    handle_pdfcraft_read,
    handle_pdfcraft_split,
    handle_wordcraft_create,
    handle_wordcraft_edit,
    handle_wordcraft_read,
)
from src.agent.tools.registry import (  # noqa: F401
    ToolRegistry,
    create_default_registry,
)

import sys as _sys
import types as _types

_REEXPORTED = frozenset(k for k, v in globals().items()
                        if not k.startswith("__") and not isinstance(v, _types.ModuleType))


class _ReexportGuard(_types.ModuleType):
    """Refuse to rebind a re-export: the submodules hold their own references, so a patch here
    would silently not apply (a stale test patch once let a real power command run)."""

    def __setattr__(self, name, value):
        if name in _REEXPORTED:
            owners = [m for m in ("base", "files", "apps", "system", "desktop", "web", "media", "comms",
                                  "productivity", "artcraft", "registry")
                      if name in vars(_sys.modules.get(f"{__name__}.{m}", _types.ModuleType("x")))]
            raise AttributeError(f"Patch the submodule that uses {name!r} ({', '.join(owners)}), "
                                 f"not the src.agent.tools package re-export.")
        super().__setattr__(name, value)

    def __delattr__(self, name):
        if name in _REEXPORTED:
            raise AttributeError(f"Cannot delete the src.agent.tools re-export {name!r}.")
        super().__delattr__(name)


_sys.modules[__name__].__class__ = _ReexportGuard
