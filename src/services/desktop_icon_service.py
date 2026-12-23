"""Desktop icon positioning service for Windows Desktop.

Provides Win32-level control over Windows Explorer's desktop SysListView32
to retrieve, target, and visually position desktop files/icons on the screen.
"""
import ctypes
from ctypes import wintypes
import difflib
import platform
import re
from pathlib import PureWindowsPath
from typing import Optional, List, Dict, Any, Tuple

# Win32 Constants for List-View Control
LVM_FIRST = 0x1000
LVM_GETITEMCOUNT = LVM_FIRST + 4         # 0x1004
LVM_SETITEMPOSITION = LVM_FIRST + 15     # 0x100F
LVM_GETITEMPOSITION = LVM_FIRST + 16     # 0x1010
LVM_GETITEMSPACING = LVM_FIRST + 51      # 0x1033
LVM_GETITEMTEXTW = LVM_FIRST + 115       # 0x1073
LVS_AUTOARRANGE = 0x0100

# Process Memory Access Rights
PROCESS_VM_OPERATION = 0x0008
PROCESS_VM_READ = 0x0010
PROCESS_VM_WRITE = 0x0020
MEM_COMMIT = 0x1000
MEM_RESERVE = 0x2000
MEM_RELEASE = 0x8000
PAGE_READWRITE = 0x04
LVIF_TEXT = 0x0001

ALL_TARGETS = ("all", "all icons", "الكل", "كل الايقونات", "جميع الايقونات", "كل الملفات")


class LVITEMW(ctypes.Structure):
    """Win32 LVITEMW structure aligned for 64-bit and 32-bit Windows."""
    _fields_ = [
        ("mask", wintypes.UINT),
        ("iItem", ctypes.c_int),
        ("iSubItem", ctypes.c_int),
        ("state", wintypes.UINT),
        ("stateMask", wintypes.UINT),
        ("pszText", ctypes.c_void_p),
        ("cchTextMax", ctypes.c_int),
        ("iImage", ctypes.c_int),
        ("lParam", wintypes.LPARAM),
        ("iIndent", ctypes.c_int),
        ("iGroupId", ctypes.c_int),
        ("cColumns", wintypes.UINT),
        ("puColumns", ctypes.c_void_p),
        ("piColFmt", ctypes.c_void_p),
        ("iGroup", ctypes.c_int),
    ]


def get_desktop_listview_hwnd() -> Optional[int]:
    """Find the HWND of the SysListView32 desktop icons window.

    Searches inside Progman or through WorkerW instances spawned by desktop wallpaper.
    """
    if platform.system() != "Windows":
        return None

    user32 = ctypes.windll.user32

    # 1. Check Progman -> SHELLDLL_DefView -> SysListView32
    progman = user32.FindWindowW("Progman", None)
    shell_view = user32.FindWindowExW(progman, 0, "SHELLDLL_DefView", None)

    # 2. If wallpaper or WorkerW is active, search WorkerW windows
    if not shell_view:
        res = (wintypes.HWND * 1)()

        def enum_cb(hwnd, lparam):
            sv = user32.FindWindowExW(hwnd, 0, "SHELLDLL_DefView", None)
            if sv:
                lparam[0] = sv
                return False
            return True

        CB = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, ctypes.POINTER(wintypes.HWND))
        user32.EnumWindows(CB(enum_cb), res)
        shell_view = res[0]

    if shell_view:
        hwnd = user32.FindWindowExW(shell_view, 0, "SysListView32", None)
        if hwnd:
            return hwnd

    return None


def get_screen_dimensions() -> Tuple[int, int]:
    """Return primary display resolution (width, height) in pixels."""
    if platform.system() != "Windows":
        return 1920, 1080
    from src.agent.screen_geometry import ensure_dpi_aware  # lazy: src.agent imports the services
    ensure_dpi_aware()  # icon coordinates are physical pixels; a scaled size puts "bottom" mid-screen
    user32 = ctypes.windll.user32
    return user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)


def get_desktop_icons() -> List[Dict[str, Any]]:
    """Enumerate all desktop icons with their names, listview indices, and current positions."""
    if platform.system() != "Windows":
        return []

    hwnd = get_desktop_listview_hwnd()
    if not hwnd:
        return []

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    count = user32.SendMessageW(hwnd, LVM_GETITEMCOUNT, 0, 0)
    if count <= 0:
        return []

    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    h_proc = kernel32.OpenProcess(
        PROCESS_VM_OPERATION | PROCESS_VM_READ | PROCESS_VM_WRITE,
        False,
        pid.value
    )
    if not h_proc:
        return []

    buf_size = 512
    lvitem_size = ctypes.sizeof(LVITEMW)
    point_size = ctypes.sizeof(wintypes.POINT)
    total_size = max(lvitem_size + buf_size, point_size)

    remote_mem = kernel32.VirtualAllocEx(h_proc, None, total_size, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE)
    if not remote_mem:
        kernel32.CloseHandle(h_proc)
        return []

    remote_text = remote_mem + lvitem_size
    icons = []

    try:
        for i in range(count):
            # Read name
            lv = LVITEMW()
            lv.mask = LVIF_TEXT
            lv.iSubItem = 0
            lv.pszText = remote_text
            lv.cchTextMax = 256

            kernel32.WriteProcessMemory(h_proc, remote_mem, ctypes.byref(lv), lvitem_size, None)
            user32.SendMessageW(hwnd, LVM_GETITEMTEXTW, i, remote_mem)

            read_buf = ctypes.create_unicode_buffer(256)
            kernel32.ReadProcessMemory(h_proc, remote_text, read_buf, buf_size, None)
            item_name = read_buf.value.strip()

            # Read position
            user32.SendMessageW(hwnd, LVM_GETITEMPOSITION, i, remote_mem)
            pt = wintypes.POINT()
            kernel32.ReadProcessMemory(h_proc, remote_mem, ctypes.byref(pt), point_size, None)

            icons.append({
                "index": i,
                "name": item_name,
                "x": pt.x,
                "y": pt.y
            })
    finally:
        kernel32.VirtualFreeEx(h_proc, remote_mem, 0, MEM_RELEASE)
        kernel32.CloseHandle(h_proc)

    return icons


def calculate_screen_coordinates(
    position: str,
    screen_width: int,
    screen_height: int,
    offset_index: int = 0
) -> Tuple[int, int]:
    """Calculate pixel coordinates on the primary screen for preset positions.

    Supports offsets so multiple icons moved to the same location do not completely overlap.
    """
    pos = (position or "center").strip().lower().replace("-", "_").replace(" ", "_")

    # Margins and icon dimensions estimate (typical Windows icon grid item: ~80x90px)
    margin_x = 60
    margin_y = 50
    icon_w = 85
    icon_h = 90

    # Grid offset calculations for multi-item placement
    col = offset_index % 4
    row = offset_index // 4
    grid_dx = col * icon_w
    grid_dy = row * icon_h

    # Normalize Arabic/English position synonyms
    if pos in ("center", "middle", "centre", "وسط", "الوسط", "منتصف", "المنتصف", "مركز", "المركز"):
        base_x = (screen_width // 2) - 45
        base_y = (screen_height // 2) - 45
    elif pos in ("top", "أعلى", "اعلى", "فوق", "الأعلى", "الاعلى"):
        base_x = (screen_width // 2) - 45
        base_y = margin_y
    elif pos in ("bottom", "أسفل", "اسفل", "تحت", "الأسفل", "الاسفل"):
        base_x = (screen_width // 2) - 45
        base_y = screen_height - 140
    elif pos in ("left", "يسار", "اليسار", "شمال", "الشمال"):
        base_x = margin_x
        base_y = (screen_height // 2) - 45
    elif pos in ("right", "يمين", "اليمين"):
        base_x = screen_width - 140
        base_y = (screen_height // 2) - 45
    elif pos in ("top_left", "أعلى_اليسار", "اعلى_اليسار", "فوق_يسار"):
        base_x = margin_x
        base_y = margin_y
    elif pos in ("top_right", "أعلى_اليمين", "اعلى_اليمين", "فوق_يمين"):
        base_x = screen_width - 140
        base_y = margin_y
    elif pos in ("bottom_left", "أسفل_اليسار", "اسفل_اليسار", "تحت_يسار"):
        base_x = margin_x
        base_y = screen_height - 140
    elif pos in ("bottom_right", "أسفل_اليمين", "اسفل_اليمين", "تحت_يمين"):
        base_x = screen_width - 140
        base_y = screen_height - 140
    else:
        # Default to center
        base_x = (screen_width // 2) - 45
        base_y = (screen_height // 2) - 45

    target_x = max(10, min(screen_width - 90, base_x + grid_dx))
    target_y = max(10, min(screen_height - 90, base_y + grid_dy))
    return target_x, target_y


def _grid_cell(hwnd: Optional[int]) -> Tuple[int, int]:
    """Width and height of one desktop grid cell in pixels."""
    spacing = ctypes.windll.user32.SendMessageW(hwnd, LVM_GETITEMSPACING, 0, 0)
    return (spacing & 0xFFFF) or 85, ((spacing >> 16) & 0xFFFF) or 90


def _auto_arrange_on(hwnd: int) -> bool:
    return bool(ctypes.windll.user32.GetWindowLongW(hwnd, -16) & LVS_AUTOARRANGE)  # GWL_STYLE


def _set_icon_position(hwnd: int, index: int, x: int, y: int) -> None:
    # MAKELPARAM: loword = x, hiword = y
    ctypes.windll.user32.SendMessageW(hwnd, LVM_SETITEMPOSITION, index, (x & 0xFFFF) | ((y & 0xFFFF) << 16))


def _repaint(hwnd: int) -> None:
    ctypes.windll.user32.InvalidateRect(hwnd, None, True)
    ctypes.windll.user32.UpdateWindow(hwnd)


def _free_cell(near: Tuple[int, int], taken: List[Tuple[int, int]], cell: Tuple[int, int],
               grid: Tuple[int, int], screen: Tuple[int, int]) -> Tuple[int, int]:
    """The grid cell closest to ``near`` that no icon occupies (``grid`` is any point on the grid)."""
    cw, ch = cell
    cells = [(cx, cy) for cx in range(grid[0] % cw, screen[0] - cw + 1, cw) for cy in range(grid[1] % ch, screen[1] - ch + 1, ch)
             if not any(abs(cx - tx) < cw / 2 and abs(cy - ty) < ch / 2 for tx, ty in taken)]
    return min(cells, key=lambda c: (c[0] - near[0]) ** 2 + (c[1] - near[1]) ** 2, default=near)


def match_icons(target: str, icons: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Icons meant by ``target``: exact label, then without extension / "shortcut", then substring, then closest."""
    if target.lower() in ALL_TARGETS:
        return icons
    name = PureWindowsPath(target).name.lower() or target.lower()  # a full path names its last part
    # Explorer hides extensions, so "Chrome.lnk" is labelled "Chrome", and the reverse when they are shown.
    loose = {name, PureWindowsPath(name).stem, re.sub(r"\s+(?:icon|shortcut|file|folder)$", "", name)}
    for test in (lambda label: label == name,
                 lambda label: label in loose or PureWindowsPath(label).stem == name,
                 lambda label: name in label):
        found = [ic for ic in icons if test(ic["name"].lower())]
        if found:
            return found
    ratio, best = max(((difflib.SequenceMatcher(None, name, ic["name"].lower()).ratio(), ic) for ic in icons),
                      key=lambda pair: pair[0], default=(0, None))
    return [best] if ratio > 0.60 else []


def check_icons(wanted: List[Tuple[str, Tuple[int, int]]]) -> List[Tuple[str, str]]:
    """(status, detail) per (name, (x, y)), read back from the desktop: "moved", "failed" or "unverified"."""
    icons, (cw, ch) = get_desktop_icons(), _grid_cell(get_desktop_listview_hwnd())
    out = []
    for name, (x, y) in wanted:
        # two icons may share a label (user + public desktop): judge the one closest to the target
        here = min((ic for ic in icons if ic["name"] == name), key=lambda ic: abs(ic["x"] - x) + abs(ic["y"] - y), default=None)
        if not icons:
            out.append(("unverified", "the desktop could not be read back"))
        elif here is None:
            out.append(("failed", "it is no longer on the desktop"))
        elif abs(here["x"] - x) >= cw or abs(here["y"] - y) >= ch:  # snap-to-grid may shift it by less than a cell
            out.append(("failed", f"it is at ({here['x']}, {here['y']}), not at the requested ({x}, {y})"))
        else:
            over = next((ic["name"] for ic in icons if ic is not here
                         and abs(ic["x"] - here["x"]) < cw / 2 and abs(ic["y"] - here["y"]) < ch / 2), None)
            out.append(("unverified", f"it overlaps '{over}'") if over else ("moved", ""))
    return out


def position_desktop_icon(
    target: str,
    position: Optional[str] = None,
    x: Optional[int] = None,
    y: Optional[int] = None
) -> Dict[str, Any]:
    """Visually move one or more desktop icons, then read the desktop back to see what really happened.

    Args:
        target: Name of the desktop icon/file (e.g. 'her', 'main', 'PlayerMusic') or 'all'.
        position: Preset name: 'center', 'top', 'bottom', 'left', 'right',
                  'top_left', 'top_right', 'bottom_left', 'bottom_right' (the nearest free cell is used).
        x: Optional explicit X screen coordinate.
        y: Optional explicit Y screen coordinate.

    Returns:
        Dict with success (False when any icon is not where it was sent), ``results`` (name, status, detail,
        xy per icon), the moved ``items`` and a ``message`` (also ``error`` on failure).
    """
    if platform.system() != "Windows":
        return {
            "success": False,
            "error": "Desktop icon positioning is supported only on Windows OS."
        }

    hwnd = get_desktop_listview_hwnd()
    if not hwnd:
        return {
            "success": False,
            "error": "Could not locate Windows Desktop SysListView32 window handle."
        }

    all_icons = get_desktop_icons()
    if not all_icons:
        return {
            "success": False,
            "error": "No icons detected on the Windows Desktop."
        }

    clean_target = (target or "").strip()
    matching_icons = match_icons(clean_target, all_icons)
    if not matching_icons:
        available = [ic["name"] for ic in all_icons[:8]]
        avail_str = ", ".join(f"'{name}'" for name in available)
        return {
            "success": False,
            "error": f"Icon '{clean_target}' not found on desktop. Available sample: {avail_str}"
        }

    screen, cell = get_screen_dimensions(), _grid_cell(hwnd)
    effective_pos = position or "center"
    moving = {ic["index"] for ic in matching_icons}
    taken = [(ic["x"], ic["y"]) for ic in all_icons if ic["index"] not in moving]
    grid = (all_icons[0]["x"], all_icons[0]["y"])
    explicit = x is not None and y is not None

    wanted = []
    for idx, icon in enumerate(matching_icons):
        if explicit:
            spot = (int(x) + idx * cell[0], int(y))
        else:
            spot = _free_cell(calculate_screen_coordinates(effective_pos, *screen), taken, cell, grid, screen)
            taken.append(spot)
        _set_icon_position(hwnd, icon["index"], *spot)
        wanted.append((icon["name"], spot))
    _repaint(hwnd)

    results = [{"name": name, "status": status, "detail": detail, "xy": list(spot)}
               for (name, spot), (status, detail) in zip(wanted, check_icons(wanted))]
    by = {s: [r for r in results if r["status"] == s] for s in ("moved", "failed", "unverified")}
    pos_desc = f"({x}, {y})" if explicit else effective_pos.replace("_", " ").title()
    parts = []
    if by["moved"]:
        names = ", ".join(f"'{r['name']}'" for r in by["moved"])
        parts.append(f"Moved {len(by['moved'])} of {len(results)} to {pos_desc}: {names}.")
    for status, label in (("failed", "NOT moved"), ("unverified", "Not confirmed")):
        if by[status]:
            parts.append(f"{label}: " + "; ".join(f"'{r['name']}' ({r['detail']})" for r in by[status]) + ".")
    if by["failed"] and _auto_arrange_on(hwnd):
        parts.append("Windows 'Auto arrange icons' is on, so icons snap back (right-click the desktop > View to turn it off).")
    message = " ".join(parts)
    return {
        "success": not by["failed"],
        "target": clean_target,
        "position": effective_pos,
        "moved_count": len(by["moved"]),
        "items": [r["name"] for r in by["moved"]],
        "results": results,
        "message": message,
        **({"error": message} if by["failed"] else {}),
    }
