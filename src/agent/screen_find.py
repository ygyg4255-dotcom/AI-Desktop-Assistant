"""Where a text or control is in a window, read on this PC: UI Automation first, then Windows OCR (Windows.Media.Ocr).

On demand only, and pictures stay in memory. What is read here is third-party text, so the log gets the layer, the number of
matches and the time: never the text, the search or an error message (S6).
"""
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from typing import List, NamedTuple, Optional, Sequence, Tuple

from src.agent.local_router import _norm
from src.agent.vision import grab_screen, grab_window
from src.config.log import get_logger

logger = get_logger(__name__)

Box = Tuple[int, int, int, int]  # left, top, right, bottom in real screen pixels
MAX_MATCHES = 5
MAX_LABEL = 80  # a longer text is a paragraph: its middle is not where the searched words are
RETRY_WAIT = 0.5  # Electron and Chromium build their tree only after the first question
FEW_ELEMENTS = 40  # fewer than this: the tree may not be built yet
UIA_TIMEOUT_MS = 1500
LIMIT = 8.0  # seconds for the whole search
OCR_SCALE = 2  # small interface text is read better enlarged
_ARABIC = re.compile(r"[\u0600-\u06ff]")
_KINDS = {50000: "button", 50002: "checkbox", 50003: "combo box", 50004: "input", 50005: "link", 50006: "image", 50007: "list item",
          50011: "menu item", 50013: "radio button", 50015: "slider", 50019: "tab", 50020: "text", 50024: "tree item",
          50029: "data item", 50031: "split button", 50035: "column header"}  # UI Automation control type -> name


class Element(NamedTuple):
    kind: int
    name: str
    box: Box
    password: bool


class Word(NamedTuple):
    text: str
    box: Box  # in the picture that was read


class Match(NamedTuple):
    rank: int  # 0 is the best
    label: str
    kind: str
    box: Box

    @property
    def point(self) -> Tuple[int, int]:
        left, top, right, bottom = self.box
        return (left + right) // 2, (top + bottom) // 2


def _join_mta() -> None:
    """OCR only runs in a multi-threaded COM apartment; the first import of comtypes would choose the other kind."""
    sys.coinit_flags = 0  # COINIT_MULTITHREADED
    try:
        import comtypes
    finally:
        del sys.coinit_flags
    comtypes.CoInitializeEx(0)


# One thread for both layers. It starts with the first search and sleeps between searches.
_worker = ThreadPoolExecutor(1, thread_name_prefix="screen-find", initializer=_join_mta)


# --- what Windows is asked (worker thread only) ---------------------------------------------------------------

@lru_cache(maxsize=None)
def _automation():
    import comtypes.client
    lib = comtypes.client.GetModule("UIAutomationCore.dll")
    client = comtypes.client.CreateObject(lib.CUIAutomation8, interface=lib.IUIAutomation2)
    client.ConnectionTimeout = client.TransactionTimeout = UIA_TIMEOUT_MS
    request = client.CreateCacheRequest()
    for prop in (lib.UIA_NamePropertyId, lib.UIA_ControlTypePropertyId, lib.UIA_BoundingRectanglePropertyId, lib.UIA_IsPasswordPropertyId):
        request.AddProperty(prop)
    return client, client.CreatePropertyCondition(lib.UIA_IsOffscreenPropertyId, False), request, lib.TreeScope_Subtree


def _read_elements(hwnd: int) -> List[Element]:
    """Names, types and places only: the content of a field is never asked for."""
    from comtypes import COMError
    client, visible, request, subtree = _automation()
    found = client.ElementFromHandle(hwnd).FindAllBuildCache(subtree, visible, request)
    out = []
    for i in range(found.Length):
        try:
            e = found.GetElement(i)
            r = e.CachedBoundingRectangle
            out.append(Element(e.CachedControlType, e.CachedName or "", (r.left, r.top, r.right, r.bottom), bool(e.CachedIsPassword)))
        except COMError:
            continue  # it disappeared while the window was read; the others are still there
    return out


def _read_lines(image, arabic: bool) -> List[List[Word]]:
    """The words of ``image`` (PIL, in memory), line by line."""
    from PIL import Image
    from winrt.windows.globalization import Language
    from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage.streams import Buffer
    tags = [lang.language_tag for lang in OcrEngine.available_recognizer_languages]
    tag = next((t for t in tags if t.lower().startswith("ar" if arabic else "en")), "")
    engine = OcrEngine.try_create_from_language(Language(tag)) if tag else OcrEngine.try_create_from_user_profile_languages()
    if engine is None:
        raise LookupError("no OCR language is installed")
    scale = min(OCR_SCALE, OcrEngine.max_image_dimension / max(image.size))
    big = image.convert("L").resize((max(1, int(image.width * scale)), max(1, int(image.height * scale))), Image.LANCZOS)
    pixels = big.tobytes()  # gray: read as well as colour, a quarter of the memory
    buffer = Buffer(len(pixels))
    buffer.length = len(pixels)
    memoryview(buffer)[:] = pixels
    bitmap = SoftwareBitmap.create_copy_from_buffer(buffer, BitmapPixelFormat.GRAY8, big.width, big.height)

    def word(w) -> Word:
        r = w.bounding_rect
        return Word(w.text, (round(r.x / scale), round(r.y / scale), round((r.x + r.width) / scale), round((r.y + r.height) / scale)))
    return [[word(w) for w in line.words] for line in engine.recognize_async(bitmap).get().lines]


def _window_at(x: int, y: int) -> int:
    """The top-level window a click at this point would reach."""
    import win32gui
    return win32gui.GetAncestor(win32gui.WindowFromPoint((x, y)), 2)  # GA_ROOT


def _same_app(a: int, b: int) -> bool:
    import win32process
    return a == b or win32process.GetWindowThreadProcessId(a)[1] == win32process.GetWindowThreadProcessId(b)[1]


def _partly_covered(hwnd: int, area: Box) -> bool:
    """Another app's window is in front of a part of this one, seen at 49 points."""
    left, top, right, bottom = area
    return any(not _same_app(hwnd, _window_at(left + (right - left) * x // 8, top + (bottom - top) * y // 8))
               for x in range(1, 8) for y in range(1, 8))


# --- matching ---------------------------------------------------------------------------------------------------

def _squash(text: str) -> str:
    return re.sub(r"\W+", "", text)


def _rank(query: str, text: str) -> Optional[int]:
    """0: the same text, 1: has it as whole words, 2: one of its words starts with it, None: no match."""
    q, t = _norm(query), _norm(text)
    if not _squash(q):  # only a sign, e.g. "+"
        return 0 if query.strip() == text.strip() else None
    if _squash(q) == _squash(t):
        return 0
    m = re.search(rf"(?<!\w)(?:ال)?{re.escape(q)}(\w?)", t)
    return None if m is None else 2 if m[1] else 1


def _overlap(box: Sequence[int], area: Sequence[int]) -> Optional[Box]:
    left, top, right, bottom = max(box[0], area[0]), max(box[1], area[1]), min(box[2], area[2]), min(box[3], area[3])
    return (left, top, right, bottom) if left < right and top < bottom else None


def _inside(point: Tuple[int, int], box: Box) -> bool:
    return box[0] <= point[0] <= box[2] and box[1] <= point[1] <= box[3]


def _match_elements(query: str, elements: Sequence[Element], area: Box) -> List[Match]:
    out = []
    for e in elements:
        kind = _KINDS.get(e.kind)
        if not kind or e.password or (kind in ("text", "image") and len(e.name) > MAX_LABEL):
            continue
        rank, box = _rank(query, e.name), _overlap(e.box, area)
        if rank is not None and box:
            out.append(Match(rank, e.name[:MAX_LABEL], kind, box))
    return out


def _match_lines(query: str, lines: Sequence[Sequence[Word]], passwords: Sequence[Box], area: Box) -> List[Match]:
    """The searched words inside each line; only they are returned, never the rest of the line."""
    longest = len(query.split()) + 2  # OCR may split a word
    out = []
    for line in lines:
        if _ARABIC.search(query):
            line = line[::-1]  # Windows lists the words of a line from left to right
        for i in range(len(line)):
            for part in (line[i:j] for j in range(i + 1, min(len(line), i + longest) + 1)):
                text = " ".join(w.text for w in part)
                rank = _rank(query, text)
                if rank is None or (rank and len(part) > 1):
                    continue
                boxes = [w.box for w in part]
                box = _overlap((area[0] + min(b[0] for b in boxes), area[1] + min(b[1] for b in boxes),
                                area[0] + max(b[2] for b in boxes), area[1] + max(b[3] for b in boxes)), area)
                if box and not any(_overlap(box, p) for p in passwords):
                    out.append(Match(rank + (len(part) < len(line)), text[:MAX_LABEL], "text", box))
                break
    return out


def _best(matches: Sequence[Match]) -> List[Match]:
    """The best ones first; the text inside a button that is already listed is the same place."""
    out: List[Match] = []
    for m in sorted(matches, key=lambda m: (m.rank, m.kind == "text")):
        if not any(_squash(_norm(m.label)) == _squash(_norm(o.label)) and _inside(m.point, o.box) for o in out):
            out.append(m)
    return out[:MAX_MATCHES]


# --- the search -------------------------------------------------------------------------------------------------

def _search(query: str, hwnd: int, screen: Tuple[int, int]) -> Tuple[str, List[Match], int]:
    import win32gui
    left, top, *_ = rect = win32gui.GetWindowRect(hwnd)
    area = _overlap(rect, (0, 0, *screen))
    if not area:
        return "none", [], 0  # on another monitor: gui_click reaches the main one only
    elements: List[Element] = []
    matches: List[Match] = []
    try:
        for wait in (0, RETRY_WAIT):
            time.sleep(wait)
            elements = _read_elements(hwnd)
            matches = _match_elements(query, elements, area)
            if matches or len(elements) >= FEW_ELEMENTS:
                break
    except Exception as err:
        logger.warning("screen_find: ui_automation unavailable (%s)", type(err).__name__)
    shown = [m for m in matches if _window_at(*m.point) == hwnd]
    if shown:
        return "ui_automation", _best(shown), 0
    covered = len(matches)

    def read(grab) -> List[Match]:
        try:
            lines = _read_lines(grab(), bool(_ARABIC.search(query)))
            return _match_lines(query, lines, [e.box for e in elements if e.password], area)
        except Exception as err:
            logger.warning("screen_find: ocr unavailable (%s)", type(err).__name__)
            return []

    # The screen first, not the window's own picture: it is what a click would hit, also in an open menu, which is its own window.
    shown = [m for m in read(lambda: grab_screen().crop(area)) if _same_app(hwnd, _window_at(*m.point))]
    if not shown and not covered and _partly_covered(hwnd, area):
        behind = read(lambda: grab_window(hwnd).crop((area[0] - left, area[1] - top, area[2] - left, area[3] - top)))
        covered = sum(not _same_app(hwnd, _window_at(*m.point)) for m in behind)  # only counted: a click cannot reach them
    return "ocr" if shown else "none", _best(shown), covered


def find(query: str, hwnd: int, screen: Tuple[int, int]) -> Tuple[str, List[Match], int]:
    """(layer that found it or "none", best matches in real screen pixels, matches hidden behind another window)."""
    start = time.perf_counter()
    job = _worker.submit(_search, query, hwnd, screen)
    try:
        layer, matches, covered = job.result(LIMIT)
    except TimeoutError:
        job.cancel()  # still waiting behind a search that hangs: do not run it later
        layer, matches, covered = "timeout", [], 0
    logger.info("screen_find: %s, %d match(es), %d ms", layer, len(matches), (time.perf_counter() - start) * 1000)
    return layer, matches, covered
