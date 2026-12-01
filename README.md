# Altron — AI Desktop Assistant
# مساعد سطح المكتب الذكي (ألترون)

[![Python](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://www.python.org/)
[![UI](https://img.shields.io/badge/UI-Flask%20HUD-brightgreen.svg)](https://flask.palletsprojects.com/)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011-0078D6.svg)](https://www.microsoft.com/windows)
[![License](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**Version 1.0.0** · [Changelog](CHANGELOG.md)

---

## English

### Overview
**Altron** is an intelligent, autonomous Windows desktop assistant inspired by advanced AI agent workflows. A headless Python orchestrator (`main.py`) drives a local sci-fi "radar" HUD in your browser (Flask, `ui_server.py`), continuous voice wake-word detection, conditional speech synthesis (TTS), Win32-level desktop icon manipulation, file management, and remote smartphone control via Telegram.

### Key Capabilities
- **Radar HUD**: Local web dashboard (opened in app mode in Chromium browsers) showing live status, conversation log, hardware metrics, AI settings, and pending approval requests.
- **Voice Wake-Word & Continuous Listening**: Always-on ambient listener triggered by saying *"Altron"* (or *"ألترون"* in Arabic), with automatic pause during speech playback to avoid audio feedback.
- **Conditional Text-to-Speech (TTS)**: Context-aware voice responses with automatic Markdown and code-block stripping. Local Piper voices are preferred (fast, offline); edge-tts and Windows SAPI are fallbacks. See *Local voice (Piper)* below.
- **Desktop Icon Control**: Direct Win32 manipulation (`SysListView32`) to inspect, organize, and visually move desktop icons (center, corners, patterns, or precise coordinates).
- **PDF Generation & Reporting**: Creates beautifully formatted, styled PDF reports supporting RTL Arabic and LTR English layouts.
- **Remote Telegram Control**: Send commands and receive responses or generated documents directly on your phone via Telegram long-polling.
- **Multi-provider `ModelRouter`**: Pick the AI provider live from the English-only HUD settings: `Anthropic` (default, `claude-sonnet-5-5` / `claude-haiku-5-5`, prompt caching), `OpenAI`, `Google Gemini`, `Ollama` (local) or `Custom` (any OpenAI-compatible endpoint). Keys, models and URLs are stored per provider in `.env`, so switching never leaks one provider's key to another. See *AI Providers*.
- **Local zero-token router**: Common commands (English and Arabic) are matched locally and run with no model call. Post-tool verifiers check that an action really worked.
- **Fast, Qt-free startup**: `main.py` runs on plain threads and never imports PySide6.
- **Persistent memory (SQLite + FTS5)**: Long-term facts and outcomes live in `memory.db`. Relevant memories are retrieved per user turn in a cache-friendly way, and you can view and delete them in the HUD *Memories* panel.
- **Out-of-band Approvals**: Dangerous actions (file writes and deletes, terminal commands, sending email, ...) never run unprompted. You approve or deny each request in the HUD or with Telegram inline buttons.
- **Autonomous Multi-Step Execution**: Give one request and Altron chains tool calls until the task is done (up to 20 tool iterations per turn) instead of stopping after the first step or asking "shall I continue?". It only pauses for an approval or when something genuinely blocks it (for example a login or credential prompt).
- **Compound Tasks**: One command with several actions ("list my Desktop, delete the old PDF, then send me the report") runs every step in order. If a step needs approval, the remaining steps resume automatically once you approve, so the chain is never dropped halfway.
- **Approval PIN (optional)**: Set a PIN in the HUD settings and every dangerous approval then needs it: type it in the HUD, or reply with it in Telegram (the reply is never logged or echoed, and the message is deleted). Only a PBKDF2 hash (`APPROVAL_PIN_HASH`) is stored, wrong tries are rate-limited and locked out, and you can change or disable the PIN from the same panel. Without a PIN, the Approve/Deny buttons are used.
- **Human-readable Approval Previews**: HUD and Telegram prompts describe the action in plain language ("Delete report.pdf from your Desktop", "Restart the PC") instead of raw tool arguments. Technical details stay in a collapsed section in the HUD and are not sent to Telegram.
- **Safe Deletion**: `file_delete` moves items to the Recycle Bin instead of erasing them, and `file_restore` brings them back.
- **Directory Listing**: `file_list` shows a folder safely, so Altron no longer falls back to `terminal_execute` to browse. The Desktop resolves to your real (OneDrive-redirected) Desktop in every file tool.
- **Power Gate**: `power_control` shutdown and restart always need approval (and the PIN, if set). Lock, sleep and cancelling a shutdown run without a prompt.

### Integrations

#### Artcraft Suite (native CLI integration)
Altron reads and writes the Artcraft apps directly from Python, with no GUI clicking. Writes are staged and verified before an existing file is replaced.

| App | Tools |
|---|---|
| DeckCraft (slides) | `deckcraft_create`, `deckcraft_read`, `deckcraft_edit` |
| WordCraft (documents) | `wordcraft_create`, `wordcraft_read`, `wordcraft_edit` |
| GridCraft (spreadsheets) | `gridcraft_create`, `gridcraft_read`, `gridcraft_edit` |
| PdfCraft (PDF) | `pdfcraft_read`, `pdfcraft_merge`, `pdfcraft_split` |

Relative paths resolve against your Desktop.

#### Steam
- `steam_list_installed`: scans the local library for installed games.
- `steam_launch_game`: launches a game by validated numeric appid.
- `steam_search_store`: searches the public Steam store.
- `steam_open_store_page`: opens a store page in the Steam client.
- `steam_add_to_cart`: one atomic call that searches, opens the page, scrolls, locates the "Add to Cart" button by vision and clicks it (bounded to five attempts).
- **Safety guardrail:** Altron never checks out. Buttons labelled Checkout, Purchase or "Add to Cart and Pay" are refused, so you always complete payment yourself. Steam URIs are built only from a numeric appid, never from free text.

#### Telegram File Sharing
`telegram_send_file` sends any local file (`.deckcraft`, `.docx`, `.xlsx`, `.pdf`, images, ...) to your Telegram chat through the Bot API `sendDocument` endpoint. It falls back to your Desktop for relative paths and enforces Telegram's 50 MB limit.

#### Wi-Fi Vault
`network_control` manages Wi-Fi and Bluetooth, and keeps saved Wi-Fi passwords in a local vault (`wifi_vault.json` in the runtime directory):
- `wifi_get_password`: reads a saved network's password, stores it in the vault (encrypted with Windows DPAPI) and shows it on the HUD and the clipboard for 30 seconds. The model never sees it.
- `wifi_forget`: backs the password up to the vault, then deletes the Windows profile. It refuses if no backup was possible, unless you confirm.
- `wifi_connect_new`: adds and joins a network with a password, or reuses the vault's.

The vault file is local only and is never logged or committed.

### Approval Policy
| Tier | Behaviour | Examples |
|---|---|---|
| Safe | Runs automatically (but after Altron reads email, a web page or a browser tab, non-read-only safe tools ask until the next request) | Artcraft tools, Steam tools (including `steam_add_to_cart`), `network_control`, `app_close` / `window_close` (never ask), `window_control`, `system_control`, media control and `play_music`, notes and to-dos, reminders and scheduled-task listing/cancel, `web_search`, `web_fetch`, `open_url`, `youtube_play`, Brave browser tools, read-only Gmail (`gmail_list_messages`, `gmail_read_message`), `gui_click`, `gui_scroll`, `gui_type`, `gui_hotkey`, camera, PDF creation, `file_list`, `file_search`, `file_restore`, `process_list`, `system_info` |
| Conditional | Auto-runs for low-risk input, asks otherwise (never a blanket "allow") | `file_read`, `file_open`, `app_open`, `send_to_telegram` and `telegram_send_file` (sensitive paths ask), `claude_code_run` (asks outside Desktop project folders), `remember` (secret-looking text asks), `schedule_task` (actions that need approval ask), `power_control` (shutdown and restart ask), `terminal_execute` (asks only for shutdown/restart, move/delete and uninstall commands), `file_write` / `file_copy` (creating runs, overwriting asks) |
| Dangerous | Always asks, per call | `file_delete` (to the Recycle Bin), `file_move`, `code_edit`, `gmail_send_email`, `whatsapp_send` |

Approvals are given in the HUD or with Telegram inline buttons, or with the PIN when one is set. Voice can never approve. New tools default to Dangerous.

### AI Providers
Configure the provider in the HUD (**AI & SYSTEM CONFIGURATION**) or in `.env`. The switch is live, with no restart.

| Provider | Key | Model | Endpoint |
|---|---|---|---|
| Anthropic | `ANTHROPIC_API_KEY` | `ANTHROPIC_MODEL` | Fixed `api.anthropic.com` |
| OpenAI | `OPENAI_API_KEY` | `OPENAI_MODEL` | Fixed |
| Google Gemini | `GEMINI_API_KEY` | `GEMINI_MODEL` | Fixed |
| Ollama | none | `OLLAMA_MODEL` | `OLLAMA_BASE_URL`, loopback only |
| Custom | `CUSTOM_API_KEY` | `CUSTOM_MODEL` (required) | `CUSTOM_BASE_URL`, `https://` or loopback `http://` |

Set `AI_PROVIDER` to choose the active one. HTTP redirects are blocked so a key can never follow a redirect.

#### Local models (Ollama) hardware requirement
Running local models through Ollama smoothly with Altron's tool suite requires a dedicated **8 GB VRAM GPU**. Without one, responses and tool calls will be slow or unreliable, so use a cloud provider instead.

### Local voice (Piper)
Piper runs offline and is the preferred voice. Altron uses `en_US-joe-medium` for English and `ar_JO-kareem-medium` for Arabic, and applies the `ALTRON_VOICE_FX=ultron` chain to both Piper and edge-tts. Install the package and download the two voices once (Windows, from the project folder):

```powershell
pip install "piper-tts>=1.3.0"
python -m piper.download_voices en_US-joe-medium ar_JO-kareem-medium --download-dir "$env:USERPROFILE\.ai-desktop-assistant\voices"
```

Altron looks for the models in that folder automatically. To use other files, set `PIPER_MODEL_PATH` (English), `PIPER_MODEL_PATH_AR` (Arabic) or `PIPER_LENGTH_SCALE` (default `1.06`) in `.env`. If Piper or a model is missing, Altron falls back to edge-tts, so nothing breaks.

### Architecture
| Component | Role |
|---|---|
| `main.py` | **Official entry point.** Starts and supervises the HUD server, the voice listener and the Telegram listener on plain Python threads. |
| `ui_server.py` + `ui/` | Flask HUD server on `127.0.0.1:5000` (5001 if busy) and its web front end. |
| `src/agent/` | Agent executor (autonomous tool loop), tool registry, permission tiers, approval manager (`approvals.py`, plain-language previews and PIN checks), conversation memory, local router, verifiers, SQLite + FTS5 long-term memory (`memory_store.py`), vision and screen-coordinate helpers. |
| `src/services/` | Claude client, `ModelRouter` and OpenAI-compatible adapter, voice (VAD + faster-whisper or Groq STT, TTS), Telegram, HUD status, desktop icons, reminders, camera, media, network and Wi-Fi vault, notes, web search, `artcraft_service.py`, `steam_service.py`. |
| `src/security/` | Approval PIN hashing and verification (`pin.py`; `python -m src.security.pin` generates a hash). |
| `tests/` | pytest suite (see *Run the Tests*). |
| `src/config/` | Settings (single config precedence), runtime paths, central logging. |
| `src/app.py`, `src/ui/` | **Legacy, deprecated** PySide6 capsule UI. These are kept so old imports still work. They are no longer the supported way to run Altron. |

**Configuration precedence** (the same everywhere): explicit argument > `.env` > process environment > built-in default.

### Runtime Directory
Altron keeps all mutable state out of the project folder, which matters because the project folder may be synced by OneDrive. The state lives in `%USERPROFILE%\.ai-desktop-assistant\` (override with `ALTRON_DATA_DIR`):

| File | Purpose |
|---|---|
| `memory.json` | Short-term conversation memory |
| `status.json` | Snapshot of the HUD state |
| `telegram_offset.json` | Last processed Telegram update (prevents replaying commands after a restart) |
| `conversation_history.json` | Redacted, capped, reference-only cross-session history |
| `wifi_vault.json` | Saved Wi-Fi passwords (local only) |
| `memory.db` | Long-term memory (SQLite + FTS5) |
| `assistant.db` | Settings and history database |
| `altron.log` | Rotating log, 1 MB × 3 backups, with secrets redacted. Set `ALTRON_LOG_LEVEL=DEBUG` for more detail |

### Security Design
Altron runs tools on your desktop, so its HUD, configuration and tools are hardened (audit items S1–S8):

| ID | Protection |
|---|---|
| S1 | HUD API requires a random per-launch token (`X-HUD-Token`), a `127.0.0.1`/`localhost` Host header and a same-origin Origin. No CORS. |
| S2 | Only allow-listed providers: fixed endpoints for Anthropic, OpenAI and Gemini, Ollama on loopback only, Custom over `https://` or loopback `http://`. Keys are isolated per provider and redirects are blocked. State-changing endpoints accept JSON only. |
| S3 | The model cannot forge approval: `_`-prefixed tool input keys are stripped before dispatch. |
| S4 | Tools are tiered as safe, conditional (checked per call, e.g. sensitive paths) or dangerous (always ask). |
| S5 | Approvals are non-blocking, bound to a hash of the arguments, single-use and expiring. They are accepted from the HUD or from the owner's Telegram account, optionally behind a PIN. Voice can never approve. |
| S6 | Bot tokens and API keys are redacted from logs and errors. `.env` values are written safely. |
| S7 | No `shell=True`. Executables are resolved and launched with argument lists. |
| S8 | Runtime files live in `~/.ai-desktop-assistant/`, not in the project folder. |

**How the layers fit together.** Every tool call passes the tier check first. Safe tools run on their own. Conditional tools check the specific input, for example a sensitive path. Dangerous tools always need an approval, which the owner gives in the HUD or in Telegram, with the PIN if one is set. After Altron reads untrusted content (email, a web page, a browser tab), it asks again before most actions, so text on a page cannot quietly trigger a tool. Telegram messages count only when both the chat ID and the sender ID match the owner. A broken check always denies, never approves.

---

### ⚠️ Mandatory Telegram Bot Setup
To enable remote control from your phone and receive output messages/documents:
1. **Create your Bot**:
   - Open Telegram and search for [`@BotFather`](https://t.me/BotFather).
   - Send `/newbot` and follow instructions to choose a name and username.
   - Copy the HTTP API token (`TELEGRAM_BOT_TOKEN`).
2. **Find your Numeric Chat ID**:
   - In Telegram, message [`@userinfobot`](https://t.me/userinfobot) or [`@raw_data_bot`](https://t.me/raw_data_bot).
   - Copy your numeric ID (e.g. `123456789`).
3. **Configure `.env`**:
   - Copy `.env.example` to `.env`:
     ```bash
     copy .env.example .env
     ```
   - Open `.env` and fill in your values:
     ```env
     TELEGRAM_BOT_TOKEN=your_bot_token_here
     TELEGRAM_CHAT_ID=your_chat_id_here
     ```

---

### Installation & Getting Started

#### 1. Prerequisites
- Windows 10 or Windows 11
- Python 3.10 to 3.13
- A working microphone (for voice commands)

#### 2. Clone the Repository
```bash
git clone https://github.com/<your-username>/AI-Desktop-Assistant.git
cd AI-Desktop-Assistant
```

#### 3. Create a Virtual Environment (Recommended)
```bash
python -m venv venv
venv\Scripts\activate
```

#### 4. Install Dependencies
```bash
pip install -r requirements.txt
```

#### 5. Configure Environment Variables
Copy `.env.example` to `.env`:
```bash
copy .env.example .env
```
Edit `.env` (see `.env.example`) to set:

| Variable | Purpose |
|---|---|
| `ANTHROPIC_API_KEY` | Claude API key (required for the default provider) |
| `AI_PROVIDER`, `OPENAI_*`, `GEMINI_*`, `OLLAMA_*`, `CUSTOM_BASE_URL`, `CUSTOM_API_KEY`, `CUSTOM_MODEL` | Optional multi-provider settings (see *AI Providers*) |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Telegram remote control, approvals and file sending |
| `GROQ_API_KEY` | Optional. Sends recorded speech (STT only) to Groq Whisper; local faster-whisper is the fallback |
| `ALTRON_MIC_DEVICE`, `ALTRON_REQUIRE_WAKE_WORD` | Optional microphone and wake-word behaviour |
| `ALTRON_CAMERA_AUTOSTART` | Optional webcam warm-up (frames stay in RAM) |
| `ALTRON_VOICE_FX`, `PIPER_MODEL_PATH`, `PIPER_MODEL_PATH_AR`, `PIPER_LENGTH_SCALE` | Optional voice settings |
| `APPROVAL_PIN_HASH` | Optional approval PIN hash. Set it from the HUD settings (recommended) or with `python -m src.security.pin`. Never store the plain PIN |
| `ALTRON_DATA_DIR`, `ALTRON_LOG_LEVEL` | Optional runtime directory and log level |

You can also change the provider, model, key and language later from the HUD settings panel. Steam tools need the Steam client installed; Artcraft tools need the Artcraft apps.

#### 6. ⚠️ Important Windows Desktop Setting
To allow Altron to move and position desktop icons:
- Right-click anywhere on your Windows Desktop.
- Hover over **View**.
- **Uncheck "Auto arrange icons"** (and optionally uncheck "Align icons to grid" for smooth custom coordinates).

#### 7. Launch the Application
```bash
python main.py
```
The HUD opens in your browser at `http://127.0.0.1:5000`, and the console prints `Altron is online.` Press `Ctrl+C` to stop.

> `python -m src.app` (the PySide6 capsule UI) is deprecated and no longer maintained.

#### 8. Run the Tests
```bash
pip install pytest
pytest -p no:cacheprovider
```
`pytest.ini` limits collection to `tests/` and `test_agent.py` and disables the pytest cache, so nothing is written into the synced project folder. Tests use a temporary `ALTRON_DATA_DIR` and never touch your real `.env` or the network. The suite has 1,420 automated tests, verified on every push by GitHub Actions CI. The root `test_app.py`, `test_chat_ui.py`, `test_step3_final.py` and `test_ui_integration.py` are manual GUI scripts for the legacy UI, not part of the suite.

#### 9. Build a Windows Release (optional)
```bash
python build_exe.py
```
This builds `dist\AIDesktopAssistant\AIDesktopAssistant.exe` (onedir). The bundle includes the HUD assets, the system prompt, and a `VERSION` file. It never includes `.env`, databases, logs, Gmail or Wi-Fi vault files, or any other personal data. Put your `.env` next to the exe, or in the runtime directory, and run it from there. After a build, `pytest tests/test_release_packaging.py` checks the version, the bundled assets and that no secrets are in the output. Use `python build_exe.py --onefile` for a single file.

---

### Troubleshooting

| Symptom | What to do |
|---|---|
| The HUD does not open | Check that nothing else uses ports 5000 and 5001, then open `http://127.0.0.1:5000` yourself. |
| "I can't reach the AI provider" | Check your internet connection. Local tools (files, apps, notes, system info) still work. The HUD services panel shows the AI status. |
| "The AI provider is busy" (HTTP 429) | Wait a minute and try again. Altron retries automatically a few times first. |
| "The API key was rejected" (HTTP 401) | Update the key in the HUD settings or in `.env`. Altron never writes the key to logs. |
| Telegram does not respond | Check `TELEGRAM_CHAT_ID`. For a group chat (a negative ID), also set `TELEGRAM_OWNER_USER_ID`. Altron refuses to poll without it, and the log says so. |
| The database is damaged | Altron moves the file to `assistant.db.corrupt-<timestamp>` and starts a fresh one. Your old data stays in that renamed file. |
| "database is locked" | Altron waits up to 10 seconds for the lock. Close any other program that has the file open. |
| File tools show a different Documents or Desktop folder | Altron follows Windows Known Folders, including OneDrive redirection. Check where Windows points Documents in its folder properties. |
| No voice output or a different voice | Install Piper and the voice files (see *Local voice*). Without them Altron falls back to edge-tts. |
| Approval is refused after wrong PINs | Too many wrong PIN tries lock approvals for a while. Wait for the lockout to end, then try again. |
| You need more detail in the log | Set `ALTRON_LOG_LEVEL=DEBUG` and restart. The log is at `%USERPROFILE%\.ai-desktop-assistant\altron.log`. |

The version is in the first log line (`Starting Altron 1.0.0`) and in the `version` field of `/status`.

---

## العربية

### نظرة عامة
**ألترون (Altron)** هو مساعد سطح مكتب ذكي ومستقل لنظام ويندوز، مستوحى من أحدث تقنيات عملاء الذكاء الاصطناعي. يعمل عبر منسق رئيسي (`main.py`) مع لوحة HUD محلية في المتصفح مبنية بـ Flask (`ui_server.py`)، ونظام استماع صوتي مستمر لكلمة التنبيه ("ألترون")، ونطق صوتي ذكي (TTS)، وإمكانية تحريك وترتيب أيقونات سطح المكتب عبر Win32، وإدارة الملفات وإنشاء التقارير، والتحكم الكامل عن بُعد عبر تطبيق تيليجرام.

### أبرز المزايا
- **لوحة HUD تفاعلية**: لوحة ويب محلية تعرض الحالة وسجل المحادثة ومقاييس الجهاز والإعدادات وطلبات الموافقة على الإجراءات الخطيرة.
- **استماع صوتي مستمر لكلمة التنبيه**: تعرف دائم على الصوت عند نداء *"ألترون"* أو *"Altron"*، مع إيقاف مؤقت ذكي أثناء النطق لمنع ارتداد الصوت.
- **نطق صوتي ذكي (TTS)**: قراءة ملخصة للردود باستخدام محرك Windows SAPI الصوتي مع إزالة الأكواد وعلامات الماركداون تلقائياً.
- **تحريك أيقونات سطح المكتب**: تواصل مباشر مع نافذة `SysListView32` في نظام ويندوز للبحث عن الأيقونات ونقلها لأي مكان (الوسط، الأركان، أو إحداثيات محددة).
- **إنشاء مستندات PDF احترافية**: توليد تقارير منسقة تدعم اللغة العربية (من اليمين لليسار RTL) والإنجليزية.
- **تحكم عن بُعد عبر تيليجرام**: إرسال الأوامر واستقبال الردود والمستندات المنشأة مباشرة على هاتفك أينما كنت.
- **مزودو ذكاء اصطناعي متعددون**: Anthropic (الافتراضي، `claude-sonnet-5-5`) وOpenAI وGoogle Gemini وOllama المحلي ونقطة نهاية مخصصة متوافقة مع OpenAI، ويمكن تبديلها مباشرة من لوحة HUD. مفاتيح كل مزود معزولة في `.env`. تشغيل النماذج المحلية عبر Ollama يتطلب كرت شاشة مخصصاً بذاكرة **8 جيجابايت VRAM**.
- **موجّه محلي وذاكرة دائمة**: أوامر شائعة (عربي وإنجليزي) تُنفذ محلياً دون استدعاء نموذج، وذاكرة طويلة المدى SQLite + FTS5 (`memory.db`) يمكن إدارتها من لوحة HUD.
- **حزمة Artcraft**: إنشاء وقراءة وتعديل ملفات DeckCraft وWordCraft وGridCraft ودمج وتقسيم PdfCraft مباشرة عبر بايثون دون نقرات واجهة.
- **تكامل Steam**: فحص المكتبة المثبتة وتشغيل الألعاب والبحث في المتجر وفتح صفحات المتجر، والأداة `steam_add_to_cart` تضيف اللعبة إلى السلة فقط ولا تُكمل الدفع أبداً.
- **مشاركة الملفات عبر تيليجرام**: الأداة `telegram_send_file` ترسل أي ملف محلي إلى محادثتك (حد أقصى 50 ميغابايت).
- **خزنة Wi-Fi**: قراءة كلمات مرور الشبكات المحفوظة (`wifi_get_password`) ونسيان الشبكات مع نسخة احتياطية (`wifi_forget`) والاتصال بشبكة جديدة (`wifi_connect_new`).
- **تنفيذ مستقل متعدد الخطوات**: يُكمل المهمة بسلسلة من الأدوات (حتى 20 خطوة في الدور الواحد) دون توقف بعد أول خطوة.
- **رمز PIN للموافقات (اختياري)**: عند تفعيله يلزم إدخال الرمز في لوحة HUD أو الرد به في تيليجرام لتنفيذ أي إجراء خطير، مع وصف مفهوم للإجراء بدل المعاملات التقنية.
- **حذف آمن وقوائم المجلدات**: `file_delete` ينقل الملفات إلى سلة المحذوفات و`file_restore` يستعيدها، و`file_list` يعرض محتوى المجلد (ويدعم سطح المكتب المُعاد توجيهه إلى OneDrive). أما إيقاف التشغيل وإعادة التشغيل (`power_control`) فيتطلبان موافقة دائماً.
- **سياسة الموافقات**: الأدوات الآمنة تعمل تلقائياً، أما الكتابة والحذف والنقل والنسخ وأوامر الطرفية وإغلاق التطبيقات والكتابة بلوحة المفاتيح فتتطلب موافقتك دائماً.
- **ملفات التشغيل**: تُحفظ الذاكرة والحالة والسجل (`altron.log`) في المجلد `‎%USERPROFILE%\.ai-desktop-assistant\` خارج مجلد المشروع.

---

### ⚠️ إعداد بوت تيليجرام (إلزامي للتحكم عن بُعد)
لتفعيل ميزة التحكم عن بُعد واستلام المستندات والرسائل على هاتفك:
1. **إنشاء البوت**:
   - افتح تطبيق تيليجرام وابحث عن [`@BotFather`](https://t.me/BotFather).
   - أرسل الأمر `/newbot` واختر اسماً ومعرفاً للبوت.
   - انسخ الرمز السري الخاص بالبوت (`TELEGRAM_BOT_TOKEN`).
2. **معرفة معرف حسابك (Chat ID)**:
   - راسل البوت [`@userinfobot`](https://t.me/userinfobot) أو [`@raw_data_bot`](https://t.me/raw_data_bot).
   - انسخ المعرف الرقمي الخاص بك (مثل `123456789`).
3. **تحديث ملف `.env`**:
   - انسخ ملف `.env.example` إلى `.env`:
     ```bash
     copy .env.example .env
     ```
   - أضف بيانات البوت في ملف `.env`:
     ```env
     TELEGRAM_BOT_TOKEN=your_bot_token_here
     TELEGRAM_CHAT_ID=your_chat_id_here
     ```

---

### خطوات التثبيت والتشغيل

#### 1. المتطلبات
- نظام تشغيل Windows 10 أو Windows 11
- بايثون بالإصدار 3.10 إلى 3.13
- ميكروفون متصل لتفعيل الأوامر الصوتية

#### 2. استنساخ المشروع
```bash
git clone https://github.com/<your-username>/AI-Desktop-Assistant.git
cd AI-Desktop-Assistant
```

#### 3. إنشاء بيئة افتراضية (موصى به)
```bash
python -m venv venv
venv\Scripts\activate
```

#### 4. تثبيت المكتبات المطلوبة
```bash
pip install -r requirements.txt
```

#### 5. إعداد المتغيرات البيئية
انسخ ملف الإعدادات:
```bash
copy .env.example .env
```
قم بملء المتغيرات الخاصة بالذكاء الاصطناعي وبوت التيليجرام داخل ملف `.env`.

#### 6. ⚠️ خطوة هامة في سطح المكتب لويندوز
لكي يتمكن المساعد من نقل أيقونات سطح المكتب وترتيبها:
- انقر بزر الفأرة الأيمن على مساحة فارغة في **سطح المكتب**.
- اختر **عرض (View)**.
- **ألغِ تفعيل خيار "ترتيب الرموز تلقائياً" (Auto arrange icons)**.

#### 7. تشغيل البرنامج
```bash
python main.py
```
تُفتح لوحة HUD في المتصفح على العنوان `http://127.0.0.1:5000`. (واجهة PySide6 القديمة `python -m src.app` لم تعد مدعومة.)

#### 8. تشغيل الاختبارات
```bash
pytest -p no:cacheprovider
```

---

## License
This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.
