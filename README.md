# U.L.T.R.O.N — Secure Local AI Desktop Assistant

[![Tests](https://github.com/ygyg4255-dotcom/AI-Desktop-Assistant/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/ygyg4255-dotcom/AI-Desktop-Assistant/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.13-blue.svg)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011-0078D6.svg)](https://www.microsoft.com/windows)
[![AI](https://img.shields.io/badge/AI-Anthropic%20Claude-d97757.svg)](https://www.anthropic.com/)
[![UI](https://img.shields.io/badge/UI-Flask%20HUD-brightgreen.svg)](https://flask.palletsprojects.com/)
[![License](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**Ultron** is a local-first, autonomous desktop assistant for Windows, written in Python. It listens for a wake word, talks back, runs tools on your PC (files, apps, windows, browser, media, email) and can be driven from your phone. Every risky action goes through a permission gate that you control.

The HUD, the tools, the saved memory and the wake-word speech recognition run on your PC. Chat goes to the AI provider you choose: Anthropic Claude by default, or OpenAI, Gemini, a custom endpoint or a local Ollama model.

![Ultron HUD](docs/altron-hud.png)

**Version 1.0.0** · [Changelog](CHANGELOG.md)

---

## Key Features

- **Desktop HUD and Dynamic Island**: a local Flask "radar" HUD (live status, conversation log, system metrics, settings, pending approvals) opens in an embedded WebView2 popup. A slim black bar at the top center of the screen grows to show the full text of every reply, alert and approval request until you click it, and uses no CPU when idle. Without a message, click it for a live microphone waveform and the Settings button that opens the HUD.
- **Security-first architecture**:
  - Tiered permissions: safe tools run, conditional tools are checked per call, dangerous tools always ask. New tools default to dangerous.
  - Out-of-band approvals in the HUD or Telegram, with plain-language previews and an optional PIN (only a PBKDF2 hash is stored). Voice can never approve.
  - Untrusted-content gate: after Ultron reads email or a web page, most actions ask again, so text on a page cannot quietly trigger a tool.
  - **Lockdown Mode**: locks the workstation, then sends a Telegram alert (with a camera photo when available) if anyone touches the keyboard or mouse after a grace period.
  - User toggles for Camera, Microphone, Files and Keyboard access.
- **LAN Mobile Browser Remote with offline QR code**: opt-in (`ALTRON_REMOTE_ENABLED=true`). Scan a QR code in the HUD to open a phone page with live status, a command box and approvals. Details below.
- **Wireless Android Phone Control via ADB**: the `phone_control` tool offers a fixed allowlist of actions (status, connect, battery, media keys, push/pull files, power off, reboot). No raw `adb shell` strings are ever accepted.
- **Telegram remote control and notifications**: send commands, receive replies, files and screenshots, and approve actions with inline buttons.
- **Always-on voice**: wake word, VAD, local faster-whisper speech-to-text (optional Groq Whisper), and text-to-speech with local Piper voices (edge-tts and Windows SAPI as fallbacks).
- **Multi-provider models**: Anthropic Claude by default, switchable live to OpenAI, Gemini, Ollama or a custom OpenAI-compatible endpoint.
- **Workspaces / Routines**: one command launches a saved setup of apps, folders and URLs.
- **Persistent memory**: a user profile, a rolling conversation summary and long-term facts (SQLite + FTS5). The HUD's Memories window lists them with your habits and saved routines, and lets you edit or delete each one.
- **Recipes**: after a task, say "save that as X" and Ultron keeps the exact steps that worked, once you have approved them. "Run my recipe X" does them again, and every step still passes the permission gate.
- **Standalone Windows `.exe`**: `python build_exe.py` produces a self-contained build with no personal data inside.

### More tools

| Area | Highlights |
|---|---|
| Files and desktop | `file_list`, Recycle Bin `file_delete` and `file_restore`, desktop icon control, window and GUI automation, clipboard |
| Web | SSRF-safe fetch, `web_search`, `research` (a short summary with its sources), browser tab control, YouTube |
| Communication | Telegram, Gmail (read, archive, star, send with approval), WhatsApp |
| System | system info, battery alerts, AI usage and cost summary, Wi-Fi vault, shutdown/restart (always asks) |
| Productivity | reminders, scheduler, watch rules ("when X happens, do Y"), to-dos, notes, PDF creation |
| Integrations | Artcraft apps (DeckCraft, WordCraft, GridCraft, PdfCraft), Steam (never checks out) |

---

## Quick Start

### Prerequisites
- Windows 10 or 11
- Python 3.13
- A microphone for voice commands (optional)
- An [Anthropic API key](https://console.anthropic.com/)

### Install and run
In Windows PowerShell:
```powershell
git clone https://github.com/ygyg4255-dotcom/AI-Desktop-Assistant.git
cd AI-Desktop-Assistant
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```
If PowerShell blocks the activation script, run `Set-ExecutionPolicy -Scope Process -ExecutionPolicy RemoteSigned` first. It applies to that window only.

Open `.env` and set at least `ANTHROPIC_API_KEY`, then start Ultron:

```powershell
python main.py
```

The HUD server listens on `http://127.0.0.1:5000` (5001 if busy), and the island appears at the top of the screen: click it, then the gear, to open the HUD. Press `Ctrl+C` to stop.

To talk to it, say "Ultron" followed by your request, or press `Alt+R` to speak without the wake word.

> To let Ultron move desktop icons, right-click the Desktop, choose **View**, and turn off **Auto arrange icons**.

### Run the tests
```powershell
pip install -r requirements-dev.txt
python -W error -m pytest -p no:cacheprovider
```
`pytest.ini` limits collection to `tests/` and `test_agent.py`. Tests use a temporary `ALTRON_DATA_DIR` and never touch your real `.env` or the network. CI runs a `ruff` check and the suite on every push and pull request.

### Build the `.exe` (optional)
```powershell
python build_exe.py            # onedir: dist\Ultron\Ultron.exe
python build_exe.py --onefile  # single file
```
The bundle includes the HUD assets, the system prompt and a `VERSION` file. It never includes `.env`, databases, logs, Gmail or Wi-Fi vault files. Put your `.env` next to the exe or in the runtime directory. After a build, `pytest tests/test_release_packaging.py` checks the version, the bundled assets and that no secrets are in the output.

---

## Configuration

Copy `.env.example` to `.env` and edit it. Precedence everywhere: explicit argument > `.env` > process environment > built-in default. Most settings can also be changed in the HUD settings panel.

| Variable | Purpose |
|---|---|
| `ANTHROPIC_API_KEY` | Claude API key (required for the default provider) |
| `AI_PROVIDER`, `OPENAI_*`, `GEMINI_*`, `OLLAMA_*`, `CUSTOM_*` | Optional multi-provider settings |
| `AI_FALLBACK_PROVIDER` | Provider to use when the active one has an outage (empty = off) |
| `ALTRON_AUTO_ROUTE` | `true` picks the fast or the main Claude model for each request (default `false`) |
| `ALTRON_DAILY_BUDGET_USD` | Daily cap on the estimated cost of AI calls (`0` = no cap) |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Telegram control, approvals, file sending and Lockdown alerts |
| `TELEGRAM_OWNER_USER_ID` | Required for group chats (negative chat ID) |
| `ALTRON_REMOTE_ENABLED` | `true` enables the LAN phone remote (default `false`) |
| `ADB_PATH` | Optional full path to `adb.exe` if it is not on `PATH` |
| `APPROVAL_PIN_HASH` | Approval PIN hash. Set it from the HUD (recommended) or with `python -m src.security.pin`. Never store the plain PIN |
| `GROQ_API_KEY` | Optional. Sends speech (STT only) to Groq Whisper after the wake word is heard on this PC, or after Alt+R; local faster-whisper is the fallback |
| `ALTRON_MIC_DEVICE`, `ALTRON_REQUIRE_WAKE_WORD`, `ALTRON_CAMERA_AUTOSTART` | Microphone, wake-word and webcam behaviour |
| `ALTRON_VOICE_FX`, `PIPER_MODEL_PATH`, `PIPER_MODEL_PATH_AR`, `PIPER_LENGTH_SCALE` | Voice settings |
| `DYNAMIC_ISLAND_ENABLED` | Set `false` to disable the island overlay |
| `ALTRON_DATA_DIR`, `ALTRON_LOG_LEVEL` | Runtime directory and log level |

### AI providers
| Provider | Key | Model | Endpoint |
|---|---|---|---|
| Anthropic (default) | `ANTHROPIC_API_KEY` | `ANTHROPIC_MODEL` | Fixed `api.anthropic.com` |
| OpenAI | `OPENAI_API_KEY` | `OPENAI_MODEL` | Fixed |
| Google Gemini | `GEMINI_API_KEY` | `GEMINI_MODEL` | Fixed |
| Ollama | none | `OLLAMA_MODEL` | `OLLAMA_BASE_URL`, loopback only |
| Custom | `CUSTOM_API_KEY` | `CUSTOM_MODEL` | `CUSTOM_BASE_URL`, `https://` or loopback `http://` |

Switching is live, with no restart. Keys are stored per provider, and HTTP redirects are blocked so a key can never follow one. The `research` tool always uses Anthropic, whichever provider is active. Local models through Ollama need a GPU with about 8 GB of VRAM to be usable.

### Telegram setup
1. In Telegram, message [`@BotFather`](https://t.me/BotFather), send `/newbot`, and copy the bot token.
2. Message [`@userinfobot`](https://t.me/userinfobot) to get your numeric chat ID.
3. Put both in `.env`:
   ```env
   TELEGRAM_BOT_TOKEN=your_bot_token_here
   TELEGRAM_CHAT_ID=your_chat_id_here
   ```
Ultron only accepts messages when both the chat ID and the sender ID match the owner. You can also enter these in the HUD settings, which reloads Telegram without a restart.

### Phone Remote (LAN, offline QR)
1. Set `ALTRON_REMOTE_ENABLED=true` in `.env` and restart Ultron.
2. In the HUD, open **Phone Remote (QR)** and scan the code with your phone, which must be on the same network.
3. The phone page shows status and CPU/RAM/battery stats, takes typed commands, and lists pending approvals.

Safeguards: the remote is off by default and the server only binds to the LAN when you enable it. The phone uses its own random per-launch token, never the HUD token. Approving from the phone always requires the PIN, so a leaked link alone cannot approve anything. The QR code is generated locally and offline. The page is plain `http://` on your LAN, so the browser microphone button is hidden; use it only on networks you trust.

### Wireless Android control (ADB)
Install Android platform-tools, enable wireless debugging on the phone, and ask Ultron to connect. Status, battery, media keys and connecting run directly. File transfers, power off and reboot ask for approval.

### Local voice (Piper)
Piper runs offline and is the preferred voice. Install the package and download voices once:
```powershell
pip install "piper-tts>=1.3.0"
python -m piper.download_voices en_US-joe-medium ar_JO-kareem-medium --download-dir "$env:USERPROFILE\.ai-desktop-assistant\voices"
```
Ultron finds the models in that folder automatically. If Piper or a model is missing, it falls back to edge-tts.

---

## Security Model

### Permission tiers
| Tier | Behaviour | Examples |
|---|---|---|
| Safe | Runs automatically (after untrusted content is read, non-read-only safe tools ask until the next request) | `file_list`, `file_search`, `system_info`, media control, notes, reminders, `web_search`, `gui_*`, `app_close`, `window_close`, read-only Gmail |
| Conditional | Auto-runs for low-risk input, asks otherwise (never a blanket "allow") | `file_read`, `app_open`, `terminal_execute`, `file_write`, `file_copy`, `telegram_send_file`, `claude_code_run`, `power_control`, `phone_control`, `lockdown_mode` (disarm asks) |
| Dangerous | Always asks, per call | `file_delete`, `file_move`, `code_edit`, `gmail_send_email`, `whatsapp_send` |

Shutdown/restart, file move/delete and uninstalling programs always ask (with the PIN, if set). Closing apps never asks.

### Design principles
| ID | Protection |
|---|---|
| S1 | HUD API requires a random per-launch token (`X-HUD-Token`), a `127.0.0.1`/`localhost` Host header and a same-origin Origin. No CORS. |
| S2 | Allow-listed providers only. State-changing endpoints accept JSON only. |
| S3 | The model cannot forge approval: `_`-prefixed tool input keys are stripped before dispatch. |
| S4 | Tools are tiered as safe, conditional or dangerous. |
| S5 | Approvals are non-blocking, bound to a hash of the arguments, single-use and expiring, with optional PIN, rate limiting and lockout. Voice can never approve. |
| S6 | Tokens and API keys are redacted from logs. Wi-Fi passwords never reach the model; they go to the HUD once and the clipboard for 30 seconds. |
| S7 | No `shell=True`. Executables are resolved and launched with argument lists. |
| S8 | Runtime files live in `~/.ai-desktop-assistant/`, not in the project folder. |

A broken check always denies, never approves.

---

## Architecture

| Component | Role |
|---|---|
| `main.py` | The only entry point. Starts and supervises the HUD server, voice listener and Telegram listener on plain threads, and spawns the island process. |
| `ui_server.py` + `ui/` | Flask HUD server on `127.0.0.1:5000` and its front end, plus the phone remote page. |
| `src/agent/` | Agent loop, tool registry and tools package, permission tiers, approvals, memory, local router, verifiers. |
| `src/services/` | Claude client, model router, voice, Telegram, camera, Gmail, ADB, Lockdown, Routines, remote access, scheduler and more. |
| `src/security/` | Approval PIN hashing and verification. |
| `src/config/` | Settings, runtime paths, capability toggles, logging. |
| `src/ui/` | Dynamic Island (PySide6, separate process) and the WebView2 HUD popup. |

### Runtime directory
All mutable state lives in `%USERPROFILE%\.ai-desktop-assistant\` (override with `ALTRON_DATA_DIR`), never in the project folder: `memory.json`, `status.json`, `conversation_history.json`, `memory.db`, `scheduler.db`, `assistant.db`, `wifi_vault.json` (DPAPI-encrypted) and `ultron.log` (rotating, secrets redacted).

---

## Troubleshooting

| Symptom | What to do |
|---|---|
| The HUD does not open | Check that nothing else uses ports 5000 and 5001, then open `http://127.0.0.1:5000`. |
| "I can't reach the AI provider" | Check your internet connection. Local tools still work. |
| HTTP 429 | The provider is busy. Wait a minute; Ultron retries a few times first. |
| HTTP 401 | The API key was rejected. Update it in the HUD settings or `.env`. |
| Telegram does not respond | Check `TELEGRAM_CHAT_ID`. For a group chat, also set `TELEGRAM_OWNER_USER_ID`. |
| Phone remote does not load | Confirm `ALTRON_REMOTE_ENABLED=true`, restart, and that the phone is on the same network. Allow Ultron through the Windows firewall if prompted. |
| `adb was not found` | Install Android platform-tools and add them to `PATH`, or set `ADB_PATH`. |
| No voice output | Install Piper and its voices (see above). Otherwise Ultron falls back to edge-tts. |
| Approval refused after wrong PINs | Wait for the lockout to end, then try again. |
| Need more log detail | Set `ALTRON_LOG_LEVEL=DEBUG` and restart. The log is `%USERPROFILE%\.ai-desktop-assistant\ultron.log`. |

---

## License
This project is licensed under the MIT License. See the [LICENSE](LICENSE) file for details.
