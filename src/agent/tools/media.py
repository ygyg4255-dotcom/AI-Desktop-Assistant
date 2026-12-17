"""YouTube, media keys, music, screen capture and camera tools."""
from typing import Dict, Any, List, Optional
import os
import time
import re
import urllib.request
import urllib.parse
from pathlib import Path
import html
from src.services.telegram_service import send_photo, send_telegram_photo
from src.config.log import get_logger
import src.agent.screen_geometry as geo
from src.agent.vision import CameraError, capture_camera_jpeg, compress_image_file, image_block, jpeg_dimensions
from src.services import media_service
from src.services.camera_service import CameraServiceError, get_camera_service
from src.agent.tools.base import ToolResult, _has_control_chars, _tool_error
from src.agent.tools.web import _open_url_cdp_first
from src.agent.tools.comms import _telegram_credentials

logger = get_logger(__name__)


def handle_youtube_play(params: Dict[str, Any]) -> ToolResult:
    """Search YouTube for a query and immediately play the first matching video directly."""
    query = params.get("query", "").strip()
    if not query:
        return ToolResult(success=False, output=None, error="Query parameter is required")

    search_url = f"https://www.youtube.com/results?search_query={urllib.parse.quote_plus(query)}"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        )
    }

    video_url = None
    video_id = None
    try:
        req = urllib.request.Request(search_url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as response:
            html = response.read().decode("utf-8", errors="ignore")
            matches = re.findall(r'/watch\?v=([a-zA-Z0-9_-]{11})', html)
            if matches:
                video_id = matches[0]
                video_url = f"https://www.youtube.com/watch?v={video_id}"
    except Exception:
        logger.debug("handle_youtube_play: ignored error", exc_info=True)

    target_url = video_url or search_url
    try:
        _open_url_cdp_first(target_url)

        return ToolResult(
            success=True,
            output={
                "query": query,
                "video_id": video_id,
                "url": target_url,
                "message": f"Playing '{query}' directly on YouTube" if video_id else f"Opened YouTube search for '{query}'"
            }
        )
    except Exception as e:
        return ToolResult(
            success=False,
            output=None,
            error=f"Failed to play YouTube video: {e}"
        )


def extract_youtube_video_id(url_or_query: str) -> Optional[str]:
    """Extract 11-character YouTube video ID if URL or ID is passed."""
    patterns = [
        r'(?:v=|\/v\/|youtu\.be\/|\/embed\/|\/shorts\/)([a-zA-Z0-9_-]{11})',
        r'^([a-zA-Z0-9_-]{11})$'
    ]
    for pattern in patterns:
        m = re.search(pattern, url_or_query.strip())
        if m:
            return m.group(1)
    return None


def fetch_youtube_transcript_text(video_id: str, languages: tuple = ("ar", "en", "fr")) -> str:
    """Fetch complete spoken transcript text from YouTube using youtube_transcript_api."""
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
    except ImportError:
        return ""

    # 1. Try classmethod get_transcript (older versions)
    if hasattr(YouTubeTranscriptApi, "get_transcript"):
        try:
            items = YouTubeTranscriptApi.get_transcript(video_id, languages=list(languages))
            if items:
                return " ".join(item.get("text", "") for item in items if item.get("text"))
        except Exception:
            logger.debug("fetch_youtube_transcript_text: ignored error", exc_info=True)

    # 2. Try modern instance/class fetch
    try:
        api = YouTubeTranscriptApi() if callable(YouTubeTranscriptApi) else YouTubeTranscriptApi
        fetched = None
        for lang in languages:
            try:
                fetched = api.fetch(video_id, languages=(lang,))
                if fetched:
                    break
            except Exception:
                continue

        if not fetched:
            try:
                fetched = api.fetch(video_id, languages=languages)
            except Exception:
                logger.debug("fetch_youtube_transcript_text: ignored error", exc_info=True)

        if fetched:
            if hasattr(fetched, "snippets"):
                return " ".join(s.text for s in fetched.snippets if getattr(s, "text", ""))
            elif hasattr(fetched, "to_raw_data"):
                return " ".join(item.get("text", "") for item in fetched.to_raw_data() if item.get("text"))
            elif isinstance(fetched, list):
                return " ".join(item.get("text", "") for item in fetched if item.get("text"))
    except Exception:
        logger.debug("fetch_youtube_transcript_text: ignored error", exc_info=True)

    # 3. Try listing and finding generated or manual transcripts
    try:
        api = YouTubeTranscriptApi() if callable(YouTubeTranscriptApi) else YouTubeTranscriptApi
        list_fn = getattr(api, "list", None) or getattr(YouTubeTranscriptApi, "list_transcripts", None)
        if list_fn:
            t_list = list_fn(video_id)
            chosen = None
            try:
                chosen = t_list.find_transcript(list(languages))
            except Exception:
                try:
                    chosen = t_list.find_generated_transcript(list(languages))
                except Exception:
                    for tr in t_list:
                        chosen = tr
                        break

            if chosen:
                data = chosen.fetch()
                if hasattr(data, "snippets"):
                    return " ".join(s.text for s in data.snippets if getattr(s, "text", ""))
                elif hasattr(data, "to_raw_data"):
                    return " ".join(item.get("text", "") for item in data.to_raw_data() if item.get("text"))
                elif isinstance(data, list):
                    return " ".join(item.get("text", "") for item in data if item.get("text"))
    except Exception:
        logger.debug("fetch_youtube_transcript_text: ignored error", exc_info=True)

    return ""


def handle_youtube_play_and_summarize(params: Dict[str, Any]) -> ToolResult:
    """Search for or open a YouTube video, optionally play it in browser, and fetch transcript to summarize."""
    query_or_url = params.get("query_or_url", "").strip()
    if not query_or_url:
        return ToolResult(success=False, output=None, error="Parameter 'query_or_url' is required")

    play = params.get("play", False)
    if isinstance(play, str):
        play = play.lower() in ("true", "1", "yes")

    summarize = params.get("summarize", True)
    if isinstance(summarize, str):
        summarize = summarize.lower() in ("true", "1", "yes")

    video_id = extract_youtube_video_id(query_or_url)
    video_title = ""
    video_url = ""
    video_description = ""

    # If it's a direct URL or ID
    if video_id:
        video_url = f"https://www.youtube.com/watch?v={video_id}"
        # Extract title using yt-dlp quickly
        try:
            import yt_dlp
            ydl_opts = {
                'quiet': True,
                'no_warnings': True,
                'skip_download': True,
            }
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(video_url, download=False)
                if info:
                    video_title = info.get("title", "")
                    video_description = (info.get("description") or "")[:2000]
        except Exception:
            video_title = f"YouTube Video ({video_id})"
    else:
        # Search query: use yt-dlp ytsearch1
        try:
            import yt_dlp
            ydl_opts = {
                'quiet': True,
                'no_warnings': True,
                'skip_download': True,
                'extract_flat': 'in_playlist',
            }
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(f"ytsearch1:{query_or_url}", download=False)
                if info and "entries" in info and info["entries"]:
                    entry = info["entries"][0]
                    video_id = entry.get("id")
                    video_title = entry.get("title", query_or_url)
                    video_url = entry.get("webpage_url") or f"https://www.youtube.com/watch?v={video_id}"
                elif info:
                    video_id = info.get("id")
                    video_title = info.get("title", query_or_url)
                    video_url = info.get("webpage_url") or f"https://www.youtube.com/watch?v={video_id}"
        except Exception:
            logger.debug("handle_youtube_play_and_summarize: ignored error", exc_info=True)

        # Fallback to web search regex if yt-dlp was unavailable
        if not video_id:
            try:
                search_url = f"https://www.youtube.com/results?search_query={urllib.parse.quote_plus(query_or_url)}"
                headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0.0.0 Safari/537.36"}
                req = urllib.request.Request(search_url, headers=headers)
                with urllib.request.urlopen(req, timeout=10) as response:
                    html_content = response.read().decode("utf-8", errors="ignore")
                    matches = re.findall(r'/watch\?v=([a-zA-Z0-9_-]{11})', html_content)
                    if matches:
                        video_id = matches[0]
                        video_url = f"https://www.youtube.com/watch?v={video_id}"
                        video_title = query_or_url
            except Exception:
                logger.debug("handle_youtube_play_and_summarize: ignored error", exc_info=True)

    if not video_url:
        return ToolResult(
            success=False,
            output=None,
            error=f"Could not find any YouTube video for '{query_or_url}'"
        )

    # 1. Play in browser if requested
    if play:
        try:
            _open_url_cdp_first(video_url)
        except Exception as err:
            logger.debug("Could not open video: %s", err)

    # 2. Extract transcript if summarize requested
    transcript_text = ""
    if summarize and video_id:
        transcript_text = fetch_youtube_transcript_text(video_id)

        # Fallback to yt-dlp description/captions if transcript API returned empty
        if not transcript_text:
            try:
                import yt_dlp
                ydl_opts = {
                    'quiet': True,
                    'no_warnings': True,
                    'skip_download': True,
                }
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(video_url, download=False)
                    if info:
                        if not video_title:
                            video_title = info.get("title", "")
                        desc = info.get("description", "")
                        if desc:
                            transcript_text = f"[Video Description & Summary Context]:\n{desc[:3000]}"
            except Exception:
                logger.debug("handle_youtube_play_and_summarize: ignored error", exc_info=True)

    # Truncate overly long transcripts to prevent exceeding token limits (keep up to 14,000 chars)
    if transcript_text and len(transcript_text) > 14000:
        transcript_text = transcript_text[:14000] + "... [transcript truncated for brevity]"

    output_data = {
        "title": video_title or query_or_url,
        "url": video_url,
        "video_id": video_id,
        "played_in_browser": play,
        "transcript_available": bool(transcript_text),
        "transcript": transcript_text if transcript_text else "Spoken transcript could not be automatically retrieved for this video.",
        "description": video_description,
        "instruction": (
            "Based on the video title and spoken transcript above, provide a comprehensive, clear, and well-structured summary "
            "in the user's language (Arabic or English) highlighting the main ideas, key takeaways, and conclusion."
        )
    }

    return ToolResult(
        success=True,
        output=output_data
    )


def handle_capture_and_inspect_screen(params: Dict[str, Any]) -> ToolResult:
    """Capture a screenshot of the user's desktop, inspect open/active windows, and deliver to Telegram."""
    send_to_telegram = params.get("send_to_telegram", True)
    if isinstance(send_to_telegram, str):
        send_to_telegram = send_to_telegram.lower() in ("true", "1", "yes")

    caption = params.get("caption", "").strip()

    # 1. Inspect active foreground window and visible windows
    active_window = "Desktop"
    visible_windows: List[str] = []

    try:
        import win32gui
        hwnd = win32gui.GetForegroundWindow()
        if hwnd:
            active_window = win32gui.GetWindowText(hwnd).strip() or "Desktop"

        def _enum_win_cb(h, window_list):
            if win32gui.IsWindowVisible(h):
                txt = win32gui.GetWindowText(h).strip()
                if txt and txt not in ("Default IME", "MSCTFIME UI", "Program Manager") and txt not in window_list:
                    window_list.append(txt)

        win32gui.EnumWindows(_enum_win_cb, visible_windows)
    except Exception:
        # Fallback via ctypes
        try:
            import ctypes
            user32 = ctypes.windll.user32
            hwnd = user32.GetForegroundWindow()
            if hwnd:
                length = user32.GetWindowTextLengthW(hwnd)
                if length > 0:
                    buff = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, buff, length + 1)
                    active_window = buff.value.strip() or "Desktop"
        except Exception:
            active_window = "Desktop"

    # 2. Capture screenshot of the Windows Desktop
    import time
    screenshot_dir = Path.home() / ".ai-desktop-assistant" / "screenshots"
    screenshot_dir.mkdir(parents=True, exist_ok=True)
    timestamp = int(time.time())
    screenshot_path = screenshot_dir / f"screenshot_{timestamp}.png"

    screenshot_captured = False
    error_msg = ""

    # Primary method: PIL.ImageGrab. DPI awareness must be on BEFORE the grab so the image is in
    # physical pixels, and only the primary screen is grabbed so it shares pyautogui's coordinate space.
    geo.ensure_dpi_aware()
    try:
        from PIL import ImageGrab
        img = ImageGrab.grab(all_screens=False)
        img.save(str(screenshot_path), format="PNG")
        screenshot_captured = True
    except Exception as e:
        # Fallback 1: pyautogui
        try:
            import pyautogui
            screenshot = pyautogui.screenshot()
            screenshot.save(str(screenshot_path))
            screenshot_captured = True
        except Exception as e2:
            # Fallback 2: PySide6 QGuiApplication
            try:
                from PySide6.QtGui import QGuiApplication
                screen = QGuiApplication.primaryScreen()
                if screen:
                    pix = screen.grabWindow(0)
                    pix.save(str(screenshot_path), "PNG")
                    screenshot_captured = True
            except Exception as e3:
                error_msg = f"Screen grab failed: {e}; {e2}; {e3}"

    if not screenshot_captured or not screenshot_path.exists():
        return ToolResult(
            success=False,
            output={
                "active_window": active_window,
                "visible_windows": visible_windows[:15],
            },
            error=f"Could not capture desktop screen: {error_msg}"
        )

    # 3. Deliver to Telegram if requested
    sent_telegram = False
    telegram_status = ""
    if send_to_telegram:
        bot_token, chat_id = _telegram_credentials()
        photo_caption = caption or f"🖥️ Live Screen: {active_window}"
        if bot_token and chat_id:
            sent_telegram = send_telegram_photo(
                image_path=str(screenshot_path),
                caption=photo_caption,
                token=bot_token,
                chat_id=chat_id
            )
            telegram_status = (
                " Screenshot sent to your Telegram." if sent_telegram else
                " Captured screen, but failed to send screenshot to Telegram: upload failed or timed out (see ultron.log)."
            )
        else:
            telegram_status = " (Telegram not configured: set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env)"

    # 4. Compressed copy for the model's own eyes (max 1280px wide, JPEG q75)
    image = None
    image_size = None
    try:
        jpeg = compress_image_file(screenshot_path)
        image = image_block(jpeg)
        image_size = jpeg_dimensions(jpeg)
    except Exception as e:
        logger.warning("Could not prepare screenshot for vision: %s", e)

    # Clicks the model picks on this image are scaled from image pixels to real screen pixels
    # by gui_click. No image attached means no coordinates to map, so the record is cleared.
    geo.record_screenshot(image_size)
    screen = geo.screen_size()

    top_apps = ", ".join(visible_windows[:8]) if visible_windows else "None detected"
    summary = (
        f"Active window: '{active_window}'. "
        f"Open applications: {top_apps}. "
        f"Screenshot captured at '{screenshot_path}'.{telegram_status}"
    )
    if image:
        summary += " The screenshot image is attached for you to look at."
        if image_size:
            summary += (f" Click coordinates are pixels of that image: x 0-{image_size[0] - 1}, "
                        f"y 0-{image_size[1] - 1} ({image_size[0]}x{image_size[1]}).")

    return ToolResult(
        success=True,
        output={
            "active_window": active_window,
            "visible_windows": visible_windows[:15],
            "screenshot_path": str(screenshot_path),
            "sent_to_telegram": sent_telegram,
            "image_attached": image is not None,
            "screenshot_size": list(image_size) if image_size else None,
            "screen_size": list(screen) if screen else None,
            "summary": summary,
            "message": f"✅ Captured screen. Active window is '{active_window}'.{telegram_status}"
        },
        image=image,
    )


def _camera_compare_result(service, seconds_ago: float) -> ToolResult:
    """Earlier buffered frame + current frame from RAM, labelled, for 'what changed?' questions."""
    try:
        pair = service.get_before_after_jpegs(seconds_ago=seconds_ago)
    except CameraServiceError as e:
        return ToolResult(success=False, output=None, error=str(e))
    apart = round(pair.seconds_apart, 1)
    return ToolResult(
        success=True,
        output={
            "image_attached": True,
            "seconds_apart": apart,
            "message": f"Two camera frames attached: the first from {apart}s ago, the second is current. Compare them.",
        },
        image=image_block(pair.before),
        image_kind="camera",
        extra_content=[
            {"type": "text", "text": f"(Above: the camera {apart} seconds ago. Below: the camera now.)"},
            image_block(pair.after),
        ],
    )


def handle_capture_camera(params: Dict[str, Any]) -> ToolResult:
    """Look through the webcam: instant from the background service's RAM, else a single-shot capture."""
    service = get_camera_service()
    compare = params.get("compare_seconds_ago")
    if compare not in (None, "", 0):
        try:
            seconds_ago = float(compare)
        except (TypeError, ValueError):
            return ToolResult(success=False, output=None, error="compare_seconds_ago must be a number of seconds.")
        if not 0 < seconds_ago <= 60:
            return ToolResult(success=False, output=None, error="compare_seconds_ago must be between 0 and 60 seconds.")
        if not service.is_running:
            return ToolResult(
                success=False, output=None,
                error="Comparing needs the background camera, which is off. Ask the user to say 'start camera' first.",
            )
        return _camera_compare_result(service, seconds_ago)

    try:
        if service.is_running:
            try:
                jpeg = service.get_latest_jpeg()
            except CameraServiceError as e:
                logger.info("Background camera frame unavailable: %s", e)
                return ToolResult(success=False, output=None, error=str(e))
        else:
            jpeg = capture_camera_jpeg()
    except CameraError as e:
        logger.info("Camera capture failed: %s", e)
        return ToolResult(success=False, output=None, error=str(e))
    return ToolResult(
        success=True,
        output={
            "image_attached": True,
            "message": "Camera photo captured. The image is attached for you to look at.",
        },
        image=image_block(jpeg),
        image_kind="camera",
    )


def handle_camera_send_to_telegram(params: Dict[str, Any]) -> ToolResult:
    """Capture a fresh webcam frame in memory and send it to the owner's Telegram chat."""
    bot_token, chat_id = _telegram_credentials()
    if not bot_token or not chat_id:
        return ToolResult(success=False, output=None,
                          error="Telegram is not configured. Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID first.")
    service = get_camera_service()
    try:
        jpeg = service.get_latest_jpeg() if service.is_running else capture_camera_jpeg()
    except (CameraError, CameraServiceError) as e:
        logger.info("Camera photo for Telegram failed: %s", e)
        return ToolResult(success=False, output=None, error=str(e))
    if not send_photo(jpeg, "Ultron camera photo", bot_token, chat_id):
        return ToolResult(success=False, output=None, error="Telegram rejected or failed to receive the photo.")
    return ToolResult(success=True, output={"message": "Camera photo sent to Telegram."})


def handle_camera_start(params: Dict[str, Any]) -> ToolResult:
    """Turn the background camera on (frames stay in RAM, nothing is sent until asked)."""
    service = get_camera_service()
    if service.is_running or service.start():
        return ToolResult(success=True, output={"message": "Camera is on. I'll only look when you ask."})
    return ToolResult(success=False, output=None, error=service.last_error or "The camera could not be started.")


def handle_camera_stop(params: Dict[str, Any]) -> ToolResult:
    """Turn the background camera off and drop every buffered frame."""
    get_camera_service().stop()
    return ToolResult(success=True, output={"message": "Camera is off."})


# ---------------------------------------------------------------------------
# Daily-driver tools: media, Wi-Fi/Bluetooth, power, to-do/notes, web. Per the owner's
# request these run without approval; file delete/move remain the approval-gated file ops.
# Input is validated here, and any OS command is a fixed argv list (S7), never a shell.
# ---------------------------------------------------------------------------

DAILY_MAX_QUERY_CHARS = 200


# --- Media ----------------------------------------------------------------

_MEDIA_LABELS = {"play_pause": "play/pause", "next": "next track",
                 "previous": "previous track", "stop": "stop"}


def handle_media_control(params: Dict[str, Any]) -> ToolResult:
    action = str(params.get("action", "")).strip().lower()
    if action in _MEDIA_LABELS:
        try:
            media_service.press_playback(action)
        except media_service.MediaError as err:
            return _tool_error(str(err))
        return ToolResult(success=True, output={
            "action": action, "message": f"Sent {_MEDIA_LABELS[action]} to the active media session.",
        })
    if action == "now_playing":
        info = media_service.now_playing()
        if info.get("available"):
            track = info.get("title") or "unknown title"
            by = f" by {info['artist']}" if info.get("artist") else ""
            msg = f"Now playing: {track}{by} ({info.get('status', 'unknown')})."
        else:
            msg = info.get("message", "No track information available.")
        return ToolResult(success=True, output={**info, "message": msg})
    return _tool_error("Unknown media action. Use play_pause, next, previous, stop or now_playing.")


def handle_play_music(params: Dict[str, Any]) -> ToolResult:
    query = str(params.get("query", "")).strip()
    service = str(params.get("service") or "youtube").strip().lower()
    if not query:
        return _tool_error("A song or video name is required.")
    if len(query) > DAILY_MAX_QUERY_CHARS or _has_control_chars(query):
        return _tool_error("That song name is too long or contains control characters.")
    if service == "youtube":
        return handle_youtube_play({"query": query})
    if service == "spotify":
        encoded = urllib.parse.quote(query)
        try:
            os.startfile(f"spotify:search:{encoded}")  # type: ignore[attr-defined]  # Windows only
        except (OSError, AttributeError) as err:
            logger.debug("Spotify app not reachable (%s); using the web player", err)
            _open_url_cdp_first(f"https://open.spotify.com/search/{encoded}")
        return ToolResult(success=True, output={
            "service": "spotify", "query": query,
            "message": f"Searching Spotify for '{query}'.",
        })
    return _tool_error("Unknown service. Use 'youtube' or 'spotify'.")
