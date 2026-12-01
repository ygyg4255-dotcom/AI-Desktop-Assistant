"""ArtCraft document tools (DeckCraft, WordCraft, GridCraft, PdfCraft)."""
from typing import Dict, Any, Callable
from src.services import artcraft_service
from src.agent.tools.base import ToolResult, _tool_error


# === Create Default Registry ===

# ---------------------------------------------------------------- Artcraft (DeckCraft, WordCraft, GridCraft, PdfCraft)

def _artcraft_call(fn: Callable[..., Dict[str, Any]], *args, **kwargs) -> ToolResult:
    try:
        result = fn(*args, **kwargs)
    except artcraft_service.ArtcraftError as err:
        return _tool_error(str(err))
    return ToolResult(success=True, output=result)


def _open_flag(params: Dict[str, Any], default: bool) -> bool:
    value = params.get("open_after", default)
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return bool(value)


def handle_deckcraft_create(params: Dict[str, Any]) -> ToolResult:
    return _artcraft_call(artcraft_service.deckcraft_create, params.get("output_path", ""),
                          params.get("title", ""), params.get("slides") or [],
                          open_after=_open_flag(params, True))


def handle_deckcraft_read(params: Dict[str, Any]) -> ToolResult:
    return _artcraft_call(artcraft_service.deckcraft_read, params.get("path", ""))


def handle_deckcraft_edit(params: Dict[str, Any]) -> ToolResult:
    return _artcraft_call(artcraft_service.deckcraft_edit, params.get("path", ""),
                          params.get("operations") or [], open_after=_open_flag(params, False))


def handle_wordcraft_create(params: Dict[str, Any]) -> ToolResult:
    return _artcraft_call(artcraft_service.wordcraft_create, params.get("output_path", ""),
                          params.get("title", ""), params.get("sections") or [],
                          open_after=_open_flag(params, True))


def handle_wordcraft_read(params: Dict[str, Any]) -> ToolResult:
    return _artcraft_call(artcraft_service.wordcraft_read, params.get("path", ""))


def handle_wordcraft_edit(params: Dict[str, Any]) -> ToolResult:
    return _artcraft_call(artcraft_service.wordcraft_edit, params.get("path", ""),
                          params.get("operations") or [], open_after=_open_flag(params, False))


def handle_gridcraft_create(params: Dict[str, Any]) -> ToolResult:
    return _artcraft_call(artcraft_service.gridcraft_create, params.get("output_path", ""),
                          params.get("sheets") or None, open_after=_open_flag(params, True))


def handle_gridcraft_read(params: Dict[str, Any]) -> ToolResult:
    return _artcraft_call(artcraft_service.gridcraft_read, params.get("path", ""),
                          sheet=params.get("sheet") or None, max_rows=params.get("max_rows", 200))


def handle_gridcraft_edit(params: Dict[str, Any]) -> ToolResult:
    return _artcraft_call(artcraft_service.gridcraft_edit, params.get("path", ""),
                          params.get("operations") or [], open_after=_open_flag(params, False))


def handle_pdfcraft_read(params: Dict[str, Any]) -> ToolResult:
    return _artcraft_call(artcraft_service.pdfcraft_read, params.get("path", ""),
                          pages=params.get("pages") or None)


def handle_pdfcraft_merge(params: Dict[str, Any]) -> ToolResult:
    return _artcraft_call(artcraft_service.pdfcraft_merge, params.get("input_paths") or [],
                          params.get("output_path", ""), open_after=_open_flag(params, True))


def handle_pdfcraft_split(params: Dict[str, Any]) -> ToolResult:
    return _artcraft_call(artcraft_service.pdfcraft_split, params.get("input_path", ""),
                          params.get("page_ranges") or [], output_dir=params.get("output_dir") or None)
