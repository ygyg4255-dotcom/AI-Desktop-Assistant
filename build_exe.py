"""PyInstaller packaging script for Ultron (AI Desktop Assistant).

Bundles the official runtime: the headless ``main.py`` orchestrator plus the
Flask HUD (``ui_server.py`` serving ``ui/``). The build runs as a console app
so logs are visible and Ctrl+C shuts it down; the full log is also written to
``~/.ai-desktop-assistant/ultron.log``.

Usage:
    python build_exe.py             # onedir bundle (recommended, fast startup)
    python build_exe.py --onefile   # single portable .exe
"""
import logging
import shutil
import sys
from pathlib import Path

import PyInstaller.__main__

from src.config.version import __version__

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("build_exe")

APP_NAME = "Ultron"
# Written next to the exe so the release check can verify the built version.
VERSION_FILE_NAME = "VERSION"

# Modules PyInstaller's static analysis can miss (lazy, driver-style or
# platform-specific imports).
HIDDEN_IMPORTS = [
    # HUD server (imported by main.py; listed explicitly for safety)
    "ui_server",
    "flask",
    # agent + config modules added in the S5/S8/logging phases
    "src.agent.approvals",
    "src.config.paths",
    "src.config.log",
    "src.services.signals",
    "src.services.hud_status",
    # lazy / runtime imports
    "segno",
    "src.services.remote_access",
    "webview",
    "ddgs",
    # Windows / automation
    "sqlite3",
    "psutil",
    "ctypes",
    "winreg",
    "comtypes",
    "pythoncom",
    "win32com.client",
    "win32clipboard",
    "win32con",
    "win32gui",
    "win32pdh",
    "win32process",
    "pyautogui",
    "PIL.ImageGrab",
    # Windows OCR (screen_find); the two foundation modules are only loaded by its native code
    "winrt.windows.foundation",
    "winrt.windows.foundation.collections",
    "winrt.windows.globalization",
    "winrt.windows.graphics.imaging",
    "winrt.windows.media.ocr",
    "winrt.windows.storage.streams",
    # Voice
    "pyttsx3.drivers",
    "pyttsx3.drivers.sapi5",
    "speech_recognition",
    "pyaudio",
    "sounddevice",
    "webrtcvad",
    "edge_tts",
    "pygame",
    # Legacy QThread wrappers in voice/telegram services still import these at module level
    "PySide6.QtCore",
    "PySide6.QtGui",
    # Dynamic Island overlay (child process: Ultron.exe --island)
    "PySide6.QtWidgets",
    "src.ui.dynamic_island",
]

# Packages that ship native libraries or data files without a PyInstaller hook.
# faster_whisper: Python code + VAD model assets. ctranslate2: only its DLLs and
# data; --collect-all would also pull in ctranslate2.converters, which imports
# torch/transformers and adds gigabytes the runtime never uses.
COLLECT_ALL = ["faster_whisper"]
# piper: espeak-ng-data (phontab etc.) lives under piper/; without it the native
# espeak init aborts the whole process. Its .pyd/.dll are found by PyInstaller's hook-less analysis
# only when collected too.
COLLECT_BINARIES_AND_DATA = ["ctranslate2", "piper"]

# Never bundle these: test suites, dev-only build tooling, and heavy ML stacks
# reachable only from optional code paths (model converters, the
# speech_recognition local-whisper backend).
EXCLUDES = [
    "pytest", "_pytest", "PyInstaller",
    "ctranslate2.converters",
    "torch", "torchaudio", "torchvision", "transformers", "tensorflow",
    "whisper", "speech_recognition.recognizers.whisper_local",
]


def _write_version_file(build_dir: Path) -> Path:
    """Windows version resource: ProductName/FileDescription/InternalName = Ultron."""
    v = tuple(int(x) for x in (__version__.split(".") + ["0"] * 4)[:4])
    def s(k, val):
        return f"StringStruct('{k}', '{val}')"
    text = f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={v}, prodvers={v}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[StringFileInfo([StringTable('040904B0', [
    {s('CompanyName', 'Ultron')}, {s('FileDescription', 'Ultron')}, {s('FileVersion', __version__)},
    {s('InternalName', 'Ultron')}, {s('OriginalFilename', 'Ultron.exe')}, {s('ProductName', 'Ultron')},
    {s('ProductVersion', __version__)}])]), VarFileInfo([VarStruct('Translation', [1033, 1200])])])
"""
    build_dir.mkdir(parents=True, exist_ok=True)
    path = build_dir / "version_info.txt"
    path.write_text(text, encoding="utf-8")
    return path


def build() -> bool:
    root_dir = Path(__file__).resolve().parent
    entry_point = root_dir / "main.py"
    ui_dir = root_dir / "ui"
    if not (root_dir / "prompts" / "system_prompt.txt").is_file():
        log.error("[FAIL] Missing prompts/system_prompt.txt")
        return False
    dist_dir = root_dir / "dist"
    build_dir = root_dir / "build"
    onefile = "--onefile" in sys.argv

    for required in ("index.html", "app.js", "style.css", "remote.html", "core.js"):
        if not (ui_dir / required).is_file():
            log.error("[FAIL] Missing HUD asset: %s", ui_dir / required)
            return False

    log.info("=" * 60)
    log.info("Building %s %s with PyInstaller", APP_NAME, __version__)
    log.info("Mode: %s", "single file (--onefile)" if onefile else "directory bundle (--onedir)")
    log.info("Entry point: %s", entry_point)
    log.info("=" * 60)

    args = [
        str(entry_point),
        f"--name={APP_NAME}",
        "--windowed",  # console=False; logs go to ultron.log
        f"--icon={root_dir / 'assets' / 'ultron.ico'}",
        f"--version-file={_write_version_file(build_dir)}",
        "--clean",
        "--noconfirm",
        f"--distpath={dist_dir}",
        f"--workpath={build_dir}",
        f"--specpath={build_dir}",
        f"--paths={root_dir}",
        # build_hooks/: fixes the webrtcvad-wheels metadata name the contributed hook does not expect
        f"--additional-hooks-dir={root_dir / 'build_hooks'}",
        # ui_server.py serves <bundle>/ui next to its own module file
        f"--add-data={ui_dir};ui",
        # executor.py loads <bundle>/prompts/system_prompt.txt; without it the persona and rules vanish
        f"--add-data={root_dir / 'prompts'};prompts",
        # dynamic_island.py loads <bundle>/assets/ultron.ico as the window icon
        f"--add-data={root_dir / 'assets'};assets",
        "--onefile" if onefile else "--onedir",
    ]
    args += [f"--hidden-import={name}" for name in HIDDEN_IMPORTS]
    args += [f"--collect-all={name}" for name in COLLECT_ALL]
    for name in COLLECT_BINARIES_AND_DATA:
        args += [f"--collect-binaries={name}", f"--collect-data={name}"]
    args += [f"--exclude-module={name}" for name in EXCLUDES]

    env_example = root_dir / ".env.example"
    if env_example.exists():
        args.append(f"--add-data={env_example};.")

    log.info("Running PyInstaller...")
    PyInstaller.__main__.run(args)

    if onefile:
        exe_path = dist_dir / f"{APP_NAME}.exe"
    else:
        exe_path = dist_dir / APP_NAME / f"{APP_NAME}.exe"
        # Template next to the exe, where resolve_env_path() looks for .env
        if env_example.exists():
            shutil.copy(env_example, dist_dir / APP_NAME / ".env.example")

    log.info("=" * 60)
    if not exe_path.exists():
        log.error("[FAIL] Executable not found at %s", exe_path)
        return False
    (exe_path.parent / VERSION_FILE_NAME).write_text(__version__ + "\n", encoding="utf-8")
    log.info("[SUCCESS] Executable built: %s (%.2f MB)",
             exe_path, exe_path.stat().st_size / (1024 * 1024))
    log.info("=" * 60)
    return True


if __name__ == "__main__":
    sys.exit(0 if build() else 1)
