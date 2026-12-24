"""File tools (search, list, read, write, delete/restore, copy, move, open), terminal and code_edit."""
from typing import Dict, Any, Optional
import os
import shutil
import time
import subprocess
import platform
import re
from pathlib import Path
from src.config.log import redact_command_output, redact_secrets
from src.agent.permissions import is_sensitive_path, needs_approval_file_open, needs_approval_file_copy, needs_approval_file_read, needs_approval_file_write, needs_approval_terminal_command
from src.config.paths import KNOWN_FOLDER_NAMES, get_desktop_dir, get_known_folder, is_network_path, reject_network_path
from src.agent.tools.base import ToolResult


def resolve_user_path(value: str) -> Path:
    """Expand a tool path. 'documents/x', '~/Documents/x' and the un-redirected C:\\Users\\me\\Documents\\x
    all map to the real (OneDrive-aware) Known Folder, so every file tool sees the same directory.
    UNC/device paths raise ValueError before anything touches them (NTLM leak, audit M-6)."""
    reject_network_path(value)
    parts = re.split(r"[\\/]+", str(value or "").strip())
    if parts and parts[0] == "~":
        parts = parts[1:]
    if parts and parts[0].lower() in KNOWN_FOLDER_NAMES:
        base = get_desktop_dir() if parts[0].lower() == "desktop" else get_known_folder(parts[0])
        return base.joinpath(*[x for x in parts[1:] if x])
    path = Path(value).expanduser()
    try:  # a literal ~/<Folder>/... that Windows redirects elsewhere (OneDrive) would miss the real files
        rel = path.relative_to(Path.home())
    except ValueError:
        return path
    if rel.parts and rel.parts[0].lower() in KNOWN_FOLDER_NAMES:
        real = get_desktop_dir() if rel.parts[0].lower() == "desktop" else get_known_folder(rel.parts[0])
        if real != Path.home() / rel.parts[0]:
            return real.joinpath(*rel.parts[1:])
    return path


FILE_SEARCH_MAX_DEPTH = 8
FILE_SEARCH_TIMEOUT_S = 10


def handle_file_search(params: Dict[str, Any]) -> ToolResult:
    """Handle file search tool."""
    query = str(params.get("query") or "").strip()
    directory = params.get("directory", str(Path.home()))
    if not query:
        return ToolResult(success=False, output=None, error="A file name to search for is required.")

    try:
        results = []
        search_dir = resolve_user_path(directory)

        if not search_dir.exists():
            return ToolResult(
                success=False,
                output=None,
                error=f"Directory not found: {directory}"
            )

        needle = query.lower()
        deadline = time.monotonic() + FILE_SEARCH_TIMEOUT_S
        base_depth = len(search_dir.parts)
        truncated = False
        for dirpath, dirnames, filenames in os.walk(search_dir):  # does not follow symlinks
            if len(Path(dirpath).parts) - base_depth >= FILE_SEARCH_MAX_DEPTH:
                dirnames[:] = []
            results.extend(os.path.join(dirpath, n) for n in dirnames + filenames if needle in n.lower())
            if len(results) >= 20:  # Limit results
                del results[20:]
                break
            if time.monotonic() > deadline:
                truncated = True
                break

        output = {"files": results, "count": len(results)}
        if truncated:
            output["note"] = f"Search stopped after {FILE_SEARCH_TIMEOUT_S}s; narrow the directory for full coverage."
        return ToolResult(success=True, output=output)
    except PermissionError:
        return ToolResult(success=False, output=None, error=f"Permission denied: {directory}")
    except Exception as e:
        return ToolResult(
            success=False,
            output=None,
            error=str(e)
        )


def handle_file_list(params: Dict[str, Any]) -> ToolResult:
    """List one directory's entries (read-only; 'desktop' resolves to the real Desktop folder)."""
    directory = str(params.get("directory") or "~")
    try:
        target = resolve_user_path(directory)
        if not target.is_dir():
            return ToolResult(success=False, output=None, error=f"Directory not found: {directory}")
        entries = []
        for item in sorted(target.iterdir(), key=lambda i: (not i.is_dir(), i.name.lower()))[:200]:
            entries.append({"name": item.name, "type": "folder" if item.is_dir() else "file"})
        return ToolResult(success=True, output={"path": str(target), "entries": entries, "count": len(entries)})
    except Exception as e:
        return ToolResult(success=False, output=None, error=str(e))


def handle_file_read(params: Dict[str, Any], approved: bool = False) -> ToolResult:
    """Handle file read tool - sensitive paths (secrets, keys, browser data) need approval."""
    file_path = params.get("path", "")
    max_lines = params.get("max_lines", 100)

    if is_network_path(file_path):
        return ToolResult(success=False, output=None, error="Network (UNC) and device paths are not allowed; use a local path.")

    if not approved and needs_approval_file_read(str(resolve_user_path(file_path))):  # resolve first: no OneDrive/relative bypass
        return ToolResult(
            success=False,
            output=None,
            requires_permission=True,
            is_dangerous=True,
            permission_message=f"Read sensitive file: {file_path}"
        )

    try:
        path = resolve_user_path(file_path)
        if not path.exists():
            return ToolResult(
                success=False,
                output=None,
                error=f"File not found: {file_path}"
            )

        if not path.is_file():
            return ToolResult(
                success=False,
                output=None,
                error=f"Not a file: {file_path}"
            )

        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = []
            for i, line in enumerate(f):
                if i >= max_lines:
                    lines.append(f"... (truncated, {max_lines} lines shown)")
                    break
                lines.append(line.rstrip("\n"))

        return ToolResult(
            success=True,
            output={"content": "\n".join(lines), "path": str(path)}
        )
    except Exception as e:
        return ToolResult(
            success=False,
            output=None,
            error=str(e)
        )


def handle_file_write(params: Dict[str, Any], approved: bool = False) -> ToolResult:
    """Handle file write tool - requires permission."""
    file_path = params.get("path", "")
    content = params.get("content", "")
    try:  # encode before the file is opened: a failure here must not truncate an existing file
        data = content.encode("utf-8")
    except (AttributeError, UnicodeEncodeError) as e:
        return ToolResult(success=False, output=None, error=f"Nothing was written: content is not valid text ({e})")

    path = resolve_user_path(file_path)
    exists = path.exists()

    if not approved and needs_approval_file_write(str(path), exists):
        return ToolResult(
            success=False,
            output=None,
            requires_permission=True,
            is_dangerous=True,
            permission_message=f"{'Overwrite' if exists else 'Create'} file: {file_path} ({len(data)} bytes)"
        )

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)  # not text mode: Windows would turn \n into \r\n and the size check would fail
        bad = _verify_file(path, len(data))
        if bad:
            return ToolResult(success=False, output=None, error=f"Write not verified: {bad}")
        return ToolResult(
            success=True,
            output={
                "path": str(path),
                "bytes_written": len(data),
                "action": "overwritten" if exists else "created"
            }
        )
    except Exception as e:
        return ToolResult(success=False, output=None, error=str(e))


def handle_file_delete(params: Dict[str, Any], approved: bool = False) -> ToolResult:
    """Handle file delete tool - requires permission."""
    file_path = params.get("path", "")
    path = resolve_user_path(file_path)

    if not approved:
        return ToolResult(
            success=False,
            output=None,
            requires_permission=True,
            is_dangerous=True,
            permission_message=f"Delete file or directory: {file_path}"
        )

    if not path.exists():
        return ToolResult(success=False, output=None, error=f"File not found: {file_path}")

    try:
        _recycle(path)
        if path.exists():
            return ToolResult(success=False, output=None, error=f"Delete not verified: {path} still exists")
        return ToolResult(
            success=True,
            output={"deleted": str(path), "message": "Moved to Recycle Bin (restorable with file_restore)"}
        )
    except Exception as e:
        return ToolResult(success=False, output=None, error=str(e))


def _verify_file(path: Path, expect_size: int) -> Optional[str]:
    """None when ``path`` is a file of ``expect_size`` bytes (non-empty if expected so), else the problem."""
    if not path.is_file():
        return f"{path} does not exist"
    size = path.stat().st_size
    if size != expect_size or (expect_size and not size):
        return f"{path} has {size} bytes, expected {expect_size}"
    return None


def _recycle(path: Path) -> None:
    """Send a file/folder to the Recycle Bin via SHFileOperationW (FO_DELETE + FOF_ALLOWUNDO)."""
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT),
                    ("pFrom", wintypes.LPCWSTR), ("pTo", wintypes.LPCWSTR),
                    ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wintypes.BOOL),
                    ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]

    FO_DELETE, FOF_SILENT, FOF_NOCONFIRMATION, FOF_ALLOWUNDO, FOF_NOERRORUI = 3, 0x4, 0x10, 0x40, 0x400
    op = SHFILEOPSTRUCTW()
    op.wFunc = FO_DELETE
    op.pFrom = str(path.resolve()) + "\0"  # double-NUL terminated list
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
    rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if rc or op.fAnyOperationsAborted:
        raise OSError(f"Recycle Bin move failed (code {rc})")


_RESTORE_PS = (
    "$n=$env:ALTRON_RESTORE; $sh=New-Object -ComObject Shell.Application; "
    "$bin=$sh.Namespace(10); $m=@($bin.Items() | Where-Object { $_.Name -like \"*$n*\" "
    "-or [IO.Path]::GetFileNameWithoutExtension($_.Name) -like \"*$n*\" }); "
    "if(-not $m){ exit 3 }; $it=$m[0]; $dir=$bin.GetDetailsOf($it,1); "
    "$orig=Join-Path $dir $it.Name; $it.InvokeVerb('undelete'); Write-Output $orig"
)


def handle_file_restore(params: Dict[str, Any]) -> ToolResult:
    """Restore the first Recycle Bin item whose name matches (Shell COM 'undelete' verb)."""
    name = str(params.get("name", "")).strip()
    if not name or any(c in name for c in '*?"\r\n'):
        return ToolResult(success=False, output=None, error="A plain file name is required")
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if platform.system() != "Windows" or not ps:
        return ToolResult(success=False, output=None, error="Recycle Bin restore needs Windows PowerShell")
    try:
        proc = subprocess.run(
            [ps, "-NoProfile", "-NonInteractive", "-Command", _RESTORE_PS],
            capture_output=True, text=True, timeout=30, env={**os.environ, "ALTRON_RESTORE": name},
        )
    except Exception as e:
        return ToolResult(success=False, output=None, error=str(e))
    if proc.returncode == 3:
        return ToolResult(success=False, output=None, error=f"'{name}' was not found in the Recycle Bin")
    if proc.returncode != 0:
        return ToolResult(success=False, output=None, error=redact_secrets(proc.stderr.strip()[:300] or "Restore failed"))
    return ToolResult(success=True, output={"restored": proc.stdout.strip(),
                                            "message": f"Restored '{name}' to its original location"})


def _dir_has_sensitive(src: Path, limit: int = 20000) -> bool:
    """True if a directory source is, or contains, a sensitive path (L-3: copying ~ or AppData)."""
    try:
        if not src.is_dir():
            return False
        for n, (root, dirs, files) in enumerate(os.walk(src)):
            if n > limit or any(is_sensitive_path(os.path.join(root, x)) for x in (*dirs, *files)):
                return True  # too big to prove clean: ask
    except OSError:
        return True
    return False


def handle_file_copy(params: Dict[str, Any], approved: bool = False) -> ToolResult:
    """Handle file or directory copy - requires permission (can overwrite files)."""
    src_str = params.get("source", "")
    dst_str = params.get("destination", "")

    if not src_str or not dst_str:
        return ToolResult(success=False, output=None, error="Both 'source' and 'destination' are required")

    _s, _d = resolve_user_path(src_str), resolve_user_path(dst_str)
    _target = _d / _s.name if _d.is_dir() else _d  # where the copy would land
    if not approved and (needs_approval_file_copy(str(_s), str(_target), _target.exists())
                         or _dir_has_sensitive(_s)):
        return ToolResult(
            success=False,
            output=None,
            requires_permission=True,
            is_dangerous=True,
            permission_message=f"Copy: {src_str} -> {dst_str} (existing files may be overwritten)"
        )

    src = resolve_user_path(src_str)
    dst = resolve_user_path(dst_str)

    if not src.exists():
        return ToolResult(success=False, output=None, error=f"Source path not found: {src_str}")

    try:
        if dst.is_dir():
            dst = dst / src.name
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)

        if src.is_file():
            shutil.copy2(src, dst)
        else:
            shutil.copytree(src, dst, dirs_exist_ok=True)

        bad = _verify_file(dst, src.stat().st_size) if src.is_file() else (None if dst.is_dir() else "destination folder missing")
        if bad:
            return ToolResult(success=False, output=None, error=f"Copy not verified: {bad}")
        return ToolResult(
            success=True,
            output={"source": str(src), "destination": str(dst), "message": "Copied successfully"}
        )
    except Exception as e:
        return ToolResult(success=False, output=None, error=str(e))


def replaces_file(source: str, destination: str, copy: bool = False) -> bool:
    """True when this move or copy would overwrite an existing file for good (shown on the approval card)."""
    try:
        src, dst = resolve_user_path(source), resolve_user_path(destination)  # refuses network paths before touching them
        if copy and dst.is_dir():  # a move into a folder that already has this name fails instead
            dst = dst / src.name
        return dst.is_file() and not (src.exists() and dst.samefile(src))
    except (OSError, ValueError):
        return False


def handle_file_move(params: Dict[str, Any], approved: bool = False) -> ToolResult:
    """Handle file or directory move/rename - requires permission."""
    src_str = params.get("source", "")
    dst_str = params.get("destination", "")

    if not src_str or not dst_str:
        return ToolResult(success=False, output=None, error="Both 'source' and 'destination' are required")

    src = resolve_user_path(src_str)
    dst = resolve_user_path(dst_str)

    if not approved:
        return ToolResult(
            success=False,
            output=None,
            requires_permission=True,
            is_dangerous=True,
            permission_message=f"Move/rename: {src_str} -> {dst_str}"
                               + (" (replaces the existing file)" if replaces_file(src_str, dst_str) else "")
        )

    if not src.exists():
        return ToolResult(success=False, output=None, error=f"Source path not found: {src_str}")

    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        # Decided before the move (into an existing folder, or a rename): afterwards a renamed folder is itself a folder.
        final = dst / src.name if dst.is_dir() and not dst.samefile(src) else dst
        shutil.move(str(src), str(dst))
        if not final.exists():
            return ToolResult(success=False, output=None, error=f"Move not verified: {final} does not exist")
        if src.exists() and src.resolve() != final.resolve():
            return ToolResult(success=False, output=None, error=f"Move not verified: {src} still exists")
        return ToolResult(
            success=True,
            output={"source": str(src), "destination": str(dst), "final_path": str(final), "message": "Moved successfully"}
        )
    except Exception as e:
        return ToolResult(success=False, output=None, error=str(e))


def handle_file_open(params: Dict[str, Any], approved: bool = False) -> ToolResult:
    """Open a file with its default Windows application (executable types need approval)."""
    path_str = params.get("path", "")
    if not path_str:
        return ToolResult(success=False, output=None, error="Path is required")

    if is_network_path(path_str):
        return ToolResult(success=False, output=None, error="Network (UNC) and device paths are not allowed; use a local path.")

    path = resolve_user_path(path_str)
    if not approved and needs_approval_file_open(str(path)):
        return ToolResult(
            success=False,
            output=None,
            requires_permission=True,
            is_dangerous=True,
            permission_message=f"Open executable/script file: {path_str}"
        )

    if not path.exists():
        return ToolResult(success=False, output=None, error=f"File not found: {path_str}")

    try:
        if platform.system() == "Windows":
            os.startfile(str(path))
        elif platform.system() == "Darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])

        return ToolResult(
            success=True,
            output={"path": str(path), "message": f"Opened {path.name} in default application"}
        )
    except Exception as e:
        return ToolResult(success=False, output=None, error=str(e))


_TERMINAL_MAX_TIMEOUT, _TERMINAL_MAX_CHARS = 120, 20000


def _terminal_timeout(value) -> int:
    try:
        return max(1, min(int(value), _TERMINAL_MAX_TIMEOUT))
    except (TypeError, ValueError):
        return 60


def handle_terminal_command(params: Dict[str, Any], approved: bool = False) -> ToolResult:
    """Handle terminal command execution - requires permission."""
    command = params.get("command", "")
    shell = params.get("shell", "powershell").lower()

    if not approved and needs_approval_terminal_command(command):
        return ToolResult(
            success=False,
            output=None,
            requires_permission=True,
            is_dangerous=True,
            permission_message=f"Execute {shell} command: {command[:100]}{'...' if len(command) > 100 else ''}"
        )

    try:
        if shell == "cmd" or platform.system() != "Windows":
            cmd_args = ["cmd.exe", "/c", command] if platform.system() == "Windows" else ["/bin/sh", "-c", command]
        else:
            cmd_args = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command]

        proc = subprocess.run(
            cmd_args,
            capture_output=True,
            text=True,
            timeout=_terminal_timeout(params.get("timeout"))
        )
        # redacted before the cut: half a secret would not be recognised
        stdout, stderr = (redact_command_output(s.strip())[:_TERMINAL_MAX_CHARS] for s in (proc.stdout, proc.stderr))
        return ToolResult(
            success=(proc.returncode == 0),
            output={"stdout": stdout, "stderr": stderr, "exit_code": proc.returncode},
            error=stderr if proc.returncode != 0 else None
        )
    except subprocess.TimeoutExpired:
        return ToolResult(success=False, output=None, error="Command execution timed out")
    except Exception as e:
        return ToolResult(success=False, output=None, error=redact_secrets(str(e)))


def handle_code_edit(params: Dict[str, Any], approved: bool = False) -> ToolResult:
    """Handle targeted code search and replace within a file."""
    path_str = params.get("path", "")
    old_string = params.get("old_string", "")
    new_string = params.get("new_string", "")
    replace_all = params.get("replace_all", False)

    if not path_str:
        return ToolResult(success=False, output=None, error="File path is required")
    if not old_string:
        return ToolResult(success=False, output=None, error="Target old_string is required")

    path = resolve_user_path(path_str).resolve()
    # Ask before reading: the found/not-found/count replies below would otherwise be an
    # unapproved oracle on secret file contents (.env, keys).
    if not approved and needs_approval_file_read(str(path)):
        return ToolResult(success=False, output=None, requires_permission=True, is_dangerous=True,
                          permission_message=f"Edit sensitive file: {path.name}")
    if not path.exists():
        return ToolResult(success=False, output=None, error=f"File not found: {path}")
    if not path.is_file():
        return ToolResult(success=False, output=None, error=f"Path is not a regular file: {path}")

    try:
        content = path.read_bytes().decode("utf-8")  # raw: text mode would hide the file's line endings
    except Exception as e:
        return ToolResult(success=False, output=None, error=f"Could not read file: {e}")

    # A line break in old_string matches either ending; new_string takes the file's usual one.
    pattern = re.compile(r"\r?\n".join(re.escape(line) for line in re.split(r"\r?\n", old_string)))
    eol = "\r\n" if content.count("\r\n") * 2 > content.count("\n") else "\n"
    occurrences = len(pattern.findall(content))
    if occurrences == 0:
        return ToolResult(
            success=False,
            output=None,
            error=f"Target old_string not found in {path.name}"
        )

    if not replace_all and occurrences > 1:
        return ToolResult(
            success=False,
            output=None,
            error=f"Target old_string occurs {occurrences} times in {path.name}. Specify more unique context or set replace_all=True."
        )

    # Permission check for dangerous modification
    if not approved:
        return ToolResult(
            success=False,
            output=None,
            requires_permission=True,
            is_dangerous=True,
            permission_message=f"Edit {path.name}: replace {occurrences} occurrence(s) ({len(old_string)} chars -> {len(new_string)} chars)"
        )

    try:
        replacement = re.sub(r"\r?\n", eol, new_string)
        updated_content, count = pattern.subn(lambda _: replacement, content, count=0 if replace_all else 1)

        path.write_bytes(updated_content.encode("utf-8"))

        return ToolResult(
            success=True,
            output={
                "path": str(path),
                "occurrences_replaced": count,
                "message": f"Successfully replaced {count} occurrence(s) in {path.name}"
            }
        )
    except Exception as e:
        return ToolResult(success=False, output=None, error=f"Failed to write changes: {e}")
