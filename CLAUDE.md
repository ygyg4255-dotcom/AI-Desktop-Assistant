# Ultron AI Desktop Assistant

## Project Overview
Ultron is an autonomous Windows desktop assistant: a headless Python orchestrator with a
local Flask "radar" HUD (shown in an embedded WebView2 popup opened from the island's Settings button), always-on voice (wake word, VAD, faster-whisper STT,
TTS), desktop/file/app automation tools behind a permission gate, and remote control plus
approvals over Telegram. Chat uses the Anthropic Claude API by default (`ModelRouter` can switch it, see S2); an optional `GROQ_API_KEY` sends
recorded speech (STT only) to Groq Whisper.

## Architecture (official runtime path)
- Launch: `python main.py`. This is the only supported entry point.
- `main.py`: orchestrator. It calls `setup_logging()`, then starts the HUD server, the voice
  listener and the Telegram listener on **plain `threading.Thread`s** and supervises them.
  It must not import PySide6. `src/services/single_instance.py` (named mutex, taken right after `setup_logging()`) makes a second
  launch log a warning and exit before it touches any shared state.
  When `DYNAMIC_ISLAND_ENABLED` is true (default), it also spawns `main.py --island <pid>` (frozen: `Ultron.exe --island`):
  `src/ui/dynamic_island.py`, a PySide6 top-center island, black (#0A0A0A) with light gray content in **every** state, never a status color: a slim 196x10 bar at rest (no eyes, hover does nothing); expanded it is 326 px wide with a waveform of 4 short bars on the left (the last 4 mic samples), a Settings gear on the right and, under them, the full text of the last messages, two points larger than the system font. Only the height follows the text (36 px without one, at most 90% of the screen; a longer text scrolls with the mouse wheel).
  Rules: a click on the island expands it, or collapses it and counts its messages as seen (they are kept: the next click shows them again, until a newer one replaces them); a click elsewhere collapses only what the user opened (`OutsideClickWatcher`, polled only then); an unread message (`notify()`) keeps it open until the island is clicked or its approval is answered elsewhere. A new reply replaces the last reply, never an alert or an approval. Phases and Alt+R change nothing on the slim bar. **Only the Settings button opens the HUD popup**; the island is raised in front of it when a message arrives and when the popup opens.
  Texts come from `status.json`: `update_hud_status()` turns every `Ultron: ...` log entry into a `messages` item (id, uncut text, `alert=True` when it is not a reply) and `pending_approvals` lists the open questions (`create_request(prompt=...)`, the same text as the chat reply, so it is shown once). Both are redacted; clearing the chat empties `messages`. The file is reset at launch, so the island also shows what was raised before it started (config error, overdue reminder).
  The text is painted through a `Format_Grayscale8` image, because Windows draws emoji (most replies start with a green check mark) and ClearType edges in color. The offscreen test platform shows neither: `test_text_is_gray_in_real_windows_rendering` paints on the real one.
  The waveform is the real mic RMS from `GET /level` (launch token), sampled only while the user has the island open or is speaking; it is flat while the mic is muted or Ultron speaks. The translucent window is resized only before the island grows and after it has shrunk, never per frame; spring expand, 340 ms bezier collapse, `setMask` click-through. Timers stop when settled (0% idle CPU). It runs in its own process, polls `status.json`, exits when the parent pid dies and is terminated on shutdown.
  `src/ui/` also holds `hud_popup.py` (embedded WebView2 HUD popup, `main.py --hud-popup`; hidden from taskbar/Alt+Tab, dismissed by outside click) and `island_panel.py` (island-side popup launcher/toggle). There is no external-browser HUD launcher; the legacy PySide6 capsule UI was removed.
- `ui_server.py`: Flask HUD server on `127.0.0.1:5000` (falls back to 5001), serving `ui/`
  and the JSON API (`/status`, `/config`, `/test_config`, `/command`, `/clear_logs`,
  `/approvals`, `/approve`, `/memories` (the Memories window: facts, profile, habits, routines, recipes) and `/memories/change` (edit/delete one item, recipes only delete;
  it needs the text the page showed, because SQLite reuses ids, and refuses secret-looking text), `/reveal`, `/history` (archive tabs), `/level` (mic loudness, a number only), `/listen` (mic button = Alt+R)). Flask is required: there is no `http.server` fallback.
- `ui/`: `core.js` is the 3D core (sphere, emblem, 5 orbital rings, waveform): one scene, two renderers with the same primitives, WebGL and a
  2D canvas used when WebGL is missing, software-only or lost. 30 FPS idle, up to 60 active, still with reduced motion, 0 while hidden.
  WebView2 keeps `document.hidden` false while its window is hidden, so `hud_popup.tell_page()` sets `window.ultronHidden`: keep that call on every
  show/hide path. Metrics without a sensor are `None` and shown as "--", never estimated (weather and GPU temperature have no source;
  CPU temperature is the ACPI thermal zone). The attach and image buttons are disabled: `/command` is text only.
- `src/agent/`: `executor.py` (agent loop), `tools/` (tool package, see below),
  `permissions.py` (tiers), `approvals.py` (out-of-band approvals), `memory.py`
  (conversation memory), `history.py` (reference-only cross-session history),
  `control_intents.py` (strict whole-utterance shutdown / mute / forget commands),
  `working_state.py` (RAM only, 15 min: last listing, unfinished request, and a receipt per item (moved/copied/deleted/written,
  failed, unverified, pending); `subject()` is what "it"/"انقلها" means, i.e. the items not done of the last turn that touched any.
  The executor adds hidden failures to the reply from these receipts, and `_AUDIT_RE` questions ("هل أنت متأكد", "ماذا تقول") may only
  run `AUDIT_TOOLS`. It also keeps the folder sizes a `terminal_execute` listing measured on the Desktop (JSON or a two-column table, real
  desktop items only): `size_filter()` applies "أقل من 10MB" / "smaller than" in code, strictly, and the executor refuses
  `desktop_icon_position` for items outside it), `local_router.parse_move_command()` (the one "move X to <place>" parser: clean name or None, never the sentence),
  `verifiers.py` (post-run checks; `needs_screen()` names the actions only the screen can confirm (`gui_*`, and `app_open` of an app without a PATH
  executable): `look()` before, then `screen_changed()` compares the window in front up to 4 times in 2.8 s and never repeats the action. The executor keeps
  the outcome in `_screen_action`: no change = failure (a hotkey is only unconfirmed) and `_no_effect` refuses the same input again; `_must_look()` holds back speech
  and turns a reply without a look into one silent `capture_and_inspect_screen` call; `_screen_note()` corrects a reply that hides "unchanged" or "not seen".
  Short follow-ups (`_read_follow_up`, once per new turn): a question about what the screen shows ("بماذا اجاب", "what did it reply") while
  `working_state.on_screen()` skips the local router and looks before the first model call. "Do it" / "yes" after a reply that came from a look puts that
  reply (`working_state.screen_reply`, RAM only; history keeps a placeholder) on the user's message, marks the turn untrusted **before** any tool runs, and
  looks first. Never restore it without the taint. Not done while an approval is pending (text cannot approve) or when `pending_plan` already has the request.
  The picture is given to the model only at the end, because it makes the turn untrusted and every later step would ask for approval.
  Captures are in memory and on demand only: never add a timer or a file. `check_battery_alert_claim()` drops a reply's "battery alert is active" sentence and adds a correction when `scheduler.db` has no such alert),
  `complexity.py` (`classify_turn()`: pure, deterministic, zero-LLM classifier; L1 = a local
  intent hit, L3 = compound, 2+ tool packs or `dev_coding` matched by this message, a URL/attachment, or research
  verbs in English or Arabic; L2 otherwise. The executor labels every new turn (`Turn <id> level=Lx` at INFO; a
  resumed turn keeps its level, or becomes L3 if it read untrusted content) and records it; level and model both come from
  `ModelRouter.route()`, see "Auto model routing"). Key points:
  `approvals.py` also holds `describe_action()` (plain-language previews used by HUD and Telegram,
  no raw args in Telegram; for `terminal_execute` Telegram gets `describe_command()`: the risks and targets read from the command itself, never
  from the model's summary, "read-only" only when `_only_reads` knows every part; the full command is only in the HUD card's details (never in `ultron.log`); every preview redacts secrets, while the args hash and the approved call keep the real values;
  `plain_output()` turns tool output into lines, never JSON) and the optional PIN flow (`pin_required`, `verify_pin_and_approve`,
  rate limit and lockout). `files.py` has `file_list` (SAFE), Recycle Bin `file_delete`
  (`SHFileOperationW`), `file_restore` (SAFE) and one shared Desktop resolver (OneDrive-aware) for
  all file tools; `system.py` has `power_control` (shutdown/restart gated via `needs_approval_power_control`).
  `executor.py` runs compound requests to completion (local-intent bypass disabled for them) and
  resumes the remaining steps after an approval (always after `terminal_execute`: its output goes back to the model; resume-completion callback wired in `main.py`).
- `src/agent/watcher.py`: watch rules ("when X, do Y"), RAM only, one daemon thread per active rule and none otherwise. `step()` is one tick: a local check
  (window/screen as a 160x90 gray thumbnail against the last *different* one, `CHANGED_RATIO`; process, file tail, battery, timer), and for `visual_llm` one
  picture to the active model (`router.make_tool_request`) after a change has settled for `idle_checks` ticks, then a 60 s cooldown, at most `max_checks`.
  An unreadable or one-color picture is neither a change nor quiet. `vision.grab_window()` uses `PrintWindow(…, 2)`: `ImageGrab.grab(window=)` returns black for
  VS Code and browsers. `_Stopped` ends a rule and runs nothing, as does the time limit. The model's reason and a failed action's error text go to `notify(text, private)` as `private`: Telegram only,
  never the log, the HUD or `list_rules`. Screenshots go out from memory (`_send_picture`), not through the tool, which writes a temporary file and
  changes the click scaling of a running turn. `tools/automation.py` holds `build_rule()` (validation, frozen args, chain and step limits), `rule_action_gate()`
  (on top of `_schedule_gate`), the runner and the handlers; `approvals.describe_rule()` is the card and must name every step (`CARD_LIMIT`).
  Shutdown/restart use Windows' `/t`, sleep waits in the rule's thread; `EventWatcher.cancel` is also `cancel r1` in `control_intents.py` (no model) and is not taken
  for a PIN. `local_router._LATER_RE` keeps "when/if/after ..." requests away from the instant shortcuts.
  Its log gets ids, tool names and `log.crash_site()` (error type and code location), never an error's text or a traceback.
- `src/agent/recovery.py`: bounded self-correction, one `Recovery` per turn (it goes on after an approval). A tool that failed in 3 model replies without a
  success in between, or 5 replies of the turn with any failure, ends the turn. A refusal is never "corrected". A send that timed out may have worked: the
  next call of that tool asks first, and the chat, the HUD and the Telegram card (`create_request(repeat=)`) say so (`MAY_HAVE_WORKED`). It never runs or
  approves anything. `is_action()` says which calls belong in a recipe: a tool that is taint-exempt but does something (`app_close`, `window_close`,
  `switch_desktop`) has to be named there, or recipes leave it out.
- `src/agent/screen_find.py` (SAFE tool `screen_find`): where a text or control is in the active window, without the cloud: UI Automation, then Windows OCR
  (`winrt`) on an in-memory picture, both on one worker thread in the multi-threaded COM apartment, 8 s in all. The result is untrusted and private; the log
  gets the layer, the number of matches and the time. Password fields and places behind another app's window are never returned. OCR reads the screen,
  because that is what a click hits (an open menu is its own window); only when nothing was found there and the window is partly covered does it read
  `vision.grab_window()`, to say "behind another window". Main monitor only. The prompt sends the model to the cloud look only after it; in code, a request gets at
  most `MAX_LOOKS` (5) pictures of the screen.
- `src/agent/virtual_desktops.py` (SAFE, taint-exempt tools `workspace_status` and `switch_desktop`, SAFE `create_desktop`, CONDITIONAL `close_desktop`; handlers in `tools/desktop.py`): the documented
  `IVirtualDesktopManager` says which desktop a window is on; the order of the desktops and the one that is shown are only in Explorer's registry key
  (`VirtualDesktopIDs`, `CurrentVirtualDesktop`), and if that cannot be read the tools say so, never a guess. No `pyvda`: the internal interfaces change with
  Windows builds. Windows shows the desktop of the window that gets the focus, so `switch()` moves a small off-screen window of its own there and focuses it.
  Windows refuses that while another app has the focus, hence one mouse move by 0 pixels and a second try. The answer is the number read back.
  `create()` and `close()` press Windows' own Ctrl+Win+D / Ctrl+Win+F4 while that window has the focus (a key Windows does not take goes there, not to the user's
  program) and count the desktops again. Ctrl+Win+F4 closes whichever desktop is shown: `_close()` presses it only after reading back that the right one is. Never the last one.
  After a new desktop Explorer ignores every switch for about 0.35 s (measured), hence `NEW_SETTLE`. `close_desktop` asks when `locate()` finds windows there (their
  number is on the chat prompt, never a title) and closes an empty desktop directly; `gui_hotkey` asks for Ctrl+Win+F4, so it is no way around that. Both tools are under
  the Keyboard toggle and not taint-exempt: a change that timed out asks before a repeat, and recipes keep them without naming them in `is_action()`.
  On demand only, on one worker thread, 5 s at most; never put the windows into the context (every turn would become untrusted).
  `_open_windows()` is every desktop, `_visible_windows()` only the one that is shown (list/focus/close/move/find and the screen capture use it).
  Suspended apps are cloaked and on no desktop: left out. `_hidden_apps()` (tray) is a guess from the window's style and size, by program name only.
  Window titles are untrusted and private: redacted, never logged. `window_control` `list` (also its default action) counts as reading them (`_lists_windows()`); its
  other actions name only the window that was asked for and do not. "switch to desktop 2" / "انتقل الى سطح المكتب 2" is a local shortcut; "move to desktop 2" is not.
- `src/agent/task_view.py` (SAFE tool `move_window_to_desktop`, handler in `tools/desktop.py`): Windows denies `MoveWindowToDesktop` for another program's window, so it
  opens Task View (Win+Tab) and uses UI Automation: the card whose name is the window's title, `ShowContextMenu()`, the only entry that expands ('Move to', so no text of the
  menu is read), then the entry by position (all desktops but the shown one, then 'New desktop') with `Toggle` (`DoDefaultAction` did nothing in a trial, without an error).
  `_steady()` wants two equal reads; `check()` stops it when Task View is no longer in front or any input came. Esc is pressed only while Task View is in front.
  Success is only `GetWindowDesktopId` read afterwards. "Not confirmed:" counts as unclear in `recovery.py`, so a second try asks the user.
  Cards have no window handle: the same title twice on the shown desktop is refused, also with `hwnd`. Only windows of the shown desktop: for another one the error says to use
  `switch_desktop` first, so the tool never changes the desktop itself. Under the Keyboard toggle, not taint-exempt, and in `_UNSCHEDULABLE` (no schedule, no rule).
  Cards hold every window's title: compare them there, never return or log them. Tested on one monitor, 125% scaling, English (GB), build 26300 only.
- Recipes (`src/services/recipes.py`, `recipes.json`; the CONDITIONAL tool `recipe` in `tools/apps.py`): `WorkingState` keeps the actions that worked per user
  message (`add_step`, the last few, RAM only; `approved()` puts a step and what follows it back into the task that asked). For `save` the executor puts
  `last_task()` into the call before any gate, so the model cannot choose the steps, and `check_steps()` refuses secrets, `gui_click` / `gui_scroll`, more than 10
  steps or 6000 characters. Saving always asks, with every step on the card; `approvals.hud_only()`: a card over `TELEGRAM_CARD` (300) or with a command in it
  is approved in the HUD, and Telegram gets a notice without buttons or PIN. `run` only returns the steps: each one is a normal model call through every gate.
  A name that is in use is refused, never overwritten: the old recipe is deleted first.
  Never replay them in code, and never allow `recipe` in a rule or schedule (`_UNSCHEDULABLE`): it would report success and do nothing.
- `src/agent/tools/` (was `tools.py`): `base.py` (`Tool`, `ToolResult`, `ToolCategory`, `ToolParameter`,
  `strip_internal_keys`, tiny shared helpers; imports nothing from the agent), `registry.py` (`ToolRegistry`, 117 tools,
  `create_default_registry()`: every tool, schema and tier), and domain modules: `files.py` (file tools,
  terminal, `code_edit`), `apps.py` (app open/close, Claude Code, Steam), `system.py` (system info, battery,
  power, network/Wi-Fi, `remember`), `desktop.py` (windows, GUI automation, clipboard; every window move, resize, snap and
  swap goes through `_change_window()`, which reads the rectangle back from Windows: `verified` / `changed` come from that read, never from the request.
  `window_control` is SAFE, so it still asks after untrusted content; `restore` uses `_placed` (RAM only) and refuses once the user moved the window), `web.py` (SSRF-safe
  fetch, search, browser CDP tabs, and the SAFE `research` sub-agent tool: `web_search` for 5 results, SSRF-safe
  `web_fetch` of up to `max_sources` pages (1-5, default 3, 3000 chars each), then one isolated tool-less call to the
  fast model with no history that must return strict JSON `{summary, claims, sources}`; claims may only cite URLs
  actually fetched, raw page text never leaves the tool, a bad or missing reply returns the sources only, and the
  result taints the turn like `web_search`. **It always calls Anthropic** (`AIClient`, `AI_FAST_MODEL`, the
  Anthropic key), even when `ModelRouter` has switched chat to another provider), `media.py` (YouTube, media keys, screen capture, camera), `comms.py`
  (Telegram, Gmail, WhatsApp; Gmail inbox tools `gmail_archive`/`gmail_mark_read`/`gmail_star` are SAFE but not taint-exempt, `gmail_trash` is DANGEROUS, no permanent delete and no mute: the API has none; OAuth scope `gmail.modify`), `productivity.py` (reminders, scheduler, to-dos, notes), `automation.py` (watch rules), `artcraft.py`.
  `__init__.py` re-exports every name, so `from src.agent.tools import X` still works, but it refuses
  assignment: **tests must patch the submodule that uses a name** (`monkeypatch.setattr(tools.system,
  "_run_system_command", ...)`). A patch on the package would silently miss and run the real command.
  Import cycles are gone: no `src/agent/` module imports the `src.agent` package itself, and
  `productivity.py` imports `ToolRegistry` only under `TYPE_CHECKING`.
- `src/services/`: `ai_client.py` (Claude Messages API), `voice_service.py`
  (`SpeechRecognitionListener`, queue-based `TTSManager`), `groq_stt.py` (optional Groq
  Whisper with local faster-whisper fallback), `sentence_chunker.py` (streamed text ->
  sentences for TTS), `audio_input.py` (mic selection that skips loopback devices, post-TTS
  echo gate, energy floor), `telegram_service.py`
  (`TelegramRemoteListener`, `TelegramApprovalBridge`, send helpers; in PIN mode the owner's next
  message is consumed as the PIN reply, never logged or echoed, and deleted from the chat; all Bot API HTTP (JSON and uploads) goes through one
  pooled keep-alive `requests.Session` (IPv4 only, 2 s connect timeout, 6 connect retries: hotspots drop ~half of new TCP connects);
  `sendChatAction` has a 3 s timeout and is skipped while another is in flight; `sendMessage`
  uses a 10 s timeout with 2 retries (0.5 s, 1.5 s) on timeout/`URLError`; `getUpdates` long-polls 10 s with a 15 s socket timeout), `hud_status.py`
  (in-memory HUD state, flushed atomically to `status.json`), `signals.py` (Qt-free
  `CallbackSignal`), `service_health.py` (HUD `phase`/`approval`/`services` payload: AI, camera, Gmail, Telegram), `battery_monitor.py` (`set_battery_alert` / `list_battery_alerts` / `cancel_battery_alert`: lte = drops to, on battery; gte = charges up to, plugged in. Saved only in the `battery_alerts` table of `scheduler.db`, never in RAM, so a listed alert is a persisted one. `armed` gives one notice per crossing; `repeat` alerts re-arm 2 points back past the level. A daemon thread polls psutil every 45 s only while an alert exists and notifies via Telegram + HUD toast; `main.py` calls `start()` to resume saved alerts and stops it at shutdown), `web_search_service.py` (`web_search` tool via the `ddgs` package over plain HTTP, no browser; its results mark the turn untrusted), `usage_tracker.py` (Anthropic token and estimated USD cost per day and model in runtime `usage_stats.json`, fed by `AIClient` on every call; atomic writes, never raises; `ALTRON_DAILY_BUDGET_USD` is a hard daily cap: `check_budget()` runs before every paid request in `AIClient` and `OpenAICompatClient` and raises `BudgetError` once today's estimate reaches it; a non-numeric value also refuses, a locked `.env` keeps the last cap, Ollama is free, Groq STT and Claude Code are not counted, and calls already running can pass the cap. `PRICES` holds only rates read from the providers' pages (date in the comment); a model without one, such as `gemini-2.5-flash`, uses the assumed `UNLISTED` rate; the `usage_summary` tool reads it. It also keeps a **per-turn record**: the executor calls `begin_turn` / `finalize_turn` around each turn, storing level label, model (`local` for L1), origin, compound/tainted flags, tokens, cost, tool successes/failures, first-try recovery, an "unnecessary escalation" flag (L2/L3 turn with at most one tool call, no failure and a reply of 180 chars or less) and voice latency (STT done to first spoken sentence); capped at the last 2000 turns. `summarize_turns(days)` returns the 6 baseline KPIs), plus desktop icon and OmniRoute helpers.
- `src/security/`: `pin.py` (PBKDF2 approval PIN hash/verify; `python -m src.security.pin`).
- `src/config/`: `version.py` (`__version__ = "1.0.0"`, the only place the release version is set; read by settings, the startup log, `/status` and `build_exe.py`), `health.py` (bilingual en/ar startup diagnostics, `check_config`; never returns secrets), `settings.py` (configuration), `paths.py` (runtime dir, `get_known_folder()`: the one OneDrive-aware resolver for Desktop/Documents/Downloads/Pictures/Music/Videos, used by every file tool via `tools.resolve_user_path`), `log.py`
  (logging).
- `src/storage/`: `state_files.py` (safe JSON state reads, see S8), `sqlite_util.py` (connections that commit and close), `db.py` (`assistant.db`).
- Other `src/agent/` modules: `memory_store.py` (long-term facts, SQLite + FTS5 in `memory.db`; `source` = chat, hud or automatic, NULL shown as unknown; `add` merges similar facts, `update` never does), `tool_router.py` (sticky tool packs,
  `ALTRON_DYNAMIC_TOOLS`), `tool_prompts.py` (tool-result feedback), `vision.py` and `screen_geometry.py` (screenshots, DPI and coordinates).
- Other `src/services/` modules: `scheduler.py` (reminders and deferred actions in `scheduler.db`), `remote_access.py` (LAN phone remote, QR),
  `lockdown_service.py`, `routines.py`, `recipes.py`, `adb_service.py` (fixed allowlist, never raw `adb shell`), `wake_gate.py`, `memory_service.py` (conversation archive).

## Configuration
- Use `src.config.settings.get_config_value(*keys, default=...)` (or `Settings()`, which
  uses it). Do not read `os.environ` or `.env` directly.
- Precedence, everywhere: explicit argument > `.env` (`resolve_env_path()`) > process
  environment > default.
- `.env` writes are atomic (`update_env_file`: temp file + `os.replace`, short retry while a reader holds it). A failed read is never
  cached; `get_config_value(..., strict=True)` raises when `.env` exists but cannot be read.
- Default models live only in `settings.py`: `DEFAULT_MODEL = "claude-sonnet-5-5"` and
  `DEFAULT_FAST_MODEL = "claude-haiku-5-5"`.
- Never read, print, edit or commit `.env` (it is gitignored; only `.env.example` is tracked). A PreToolUse hook blocks edits to it; use `.env.example`.

## Runtime directory
Runtime state lives in `~/.ai-desktop-assistant/` (override with `ALTRON_DATA_DIR`), never in
the OneDrive-synced project folder. It holds `memory.json`, `status.json`,
`telegram_offset.json`, `telegram_ephemeral.json` (pending secret-message deletions, ids only), `conversation_history.json` (redacted, capped, reference-only), `usage_stats.json` (daily token/cost totals and per-turn records),
`memory.db`, `scheduler.db`, `assistant.db` and `ultron.log` (rotating: 1 MB x 3). Use
`src.config.paths.runtime_file(name)` for new files.

## Logging
- `from src.config.log import get_logger; logger = get_logger(__name__)`.
- Do not use `print()`, and do not write silent `except Exception: pass` blocks: log at
  least at DEBUG.
- Every handler formats through `RedactingFormatter` (`redact_secrets`), which removes bot
  tokens and `sk-ant-` keys. Still pass known secrets explicitly:
  `redact_secrets(err, token)`.
- `ALTRON_LOG_LEVEL` sets the level (default INFO).

## Security design (audit S1–S8): keep these invariants
- **S1 HUD auth:** a per-launch random token is injected into `index.html` and must be sent
  as `X-HUD-Token` (constant-time compare). The Host header must be
  `127.0.0.1:<port>`/`localhost:<port>`, and any Origin must match. No CORS headers.
- **S2 JSON-only, allow-listed providers:** `AIClient` stays hard-coded to `api.anthropic.com`
  (prompt caching). `ModelRouter` can switch live to openai/gemini/ollama/custom through
  `src/services/openai_compat.py`: fixed endpoints for openai/gemini, Ollama loopback only,
  custom `https://` or loopback `http://`; a text-only model gets a note instead of the picture and its reply carries `images_dropped` (Ollama is asked through `/api/show`); keys stay per provider (`PROVIDER_ENV`). Another provider is used during an
  outage only if `AI_FALLBACK_PROVIDER` names it (see "Provider fallback"). The `research` tool's
  summarizer is the exception to live switching: it always goes to `api.anthropic.com` via `AIClient`. State-changing endpoints require
  `Content-Type: application/json`. Config values cannot contain line breaks. The only
  other host is `api.groq.com`, hard-coded in `groq_stt.py` and used solely for audio
  transcription (never chat, never configurable). Audio is uploaded only after local Whisper hears something close to the wake
  word (`wake_gate.sounds_like_wake_word`), after Alt+R / the HUD mic button (`/listen`) / a bare "Ultron", or with `ALTRON_REQUIRE_WAKE_WORD=false`. No local model: nothing else is uploaded.
- **S3 approval cannot be forged:** `Tool.run` strips every `_`-prefixed key from model input.
  Approval arrives only as the executor's `approved=` kwarg.
- **S4 tiers:** SAFE (auto), CONDITIONAL (per-call `needs_approval_*` check, no blanket
  allow), DANGEROUS (always ask). New tools default to DANGEROUS. See the
  `permission-gate-review` skill. `telegram_send_file` and `claude_code_run` are CONDITIONAL
  (sensitive paths, or outside a Desktop project, ask). `app_close` / `window_close` stay SAFE (`app_close` hard-refuses Ultron and all ancestor PIDs; `window_close` also refuses an ancestor's only window and its host window, but may close unrelated sibling windows of a multi-window ancestor like VS Code): never
  add an approval, PIN or confirmation loop to closing apps.
- **PIN policy (3 categories):** only (1) shutdown/restart, (2) file move/delete and (3) app/program uninstall always ask
  (PIN when set). `gui_type`, `gui_hotkey`, `gui_click`, `system_info`, file read/create and app launch/close run directly.
  `terminal_execute` / `file_write` / `file_copy` are CONDITIONAL: `needs_approval_terminal_command` asks for power, move/delete,
  uninstall and unclassifiable (encoded / `iex`) commands; overwriting asks. `code_edit`, `gmail_send_email`, `whatsapp_send` stay
  DANGEROUS. After email/web/screen text or a list of window titles is read, non-exempt tools still ask (taint gate); a look without `send_to_telegram` is a read and does not. Approving one such step covers the rest of that
  resumed turn until it reads new untrusted content; `TAINT_ALWAYS_ASK_TOOLS` (run code or open a URL) always ask again.
- **User permission toggles:** HUD `/settings*` routes (Telegram setup with live reload, microphone device, Camera/Microphone/Files/Keyboard toggles, Start with Windows via `src/services/startup.py`). Toggles live in `src/config/capabilities.py` (`ALTRON_ALLOW_*`) and are enforced in `Tool.run` (even for approved calls), `CameraService.start` and the voice listener's pause check. The Telegram token is never returned by any GET.
- **S5 unreadable `.env`:** `pin.configured_hash()` returns `pin.UNREADABLE`, so every approval and PIN-gated setting is refused
  (`config_unreadable`, HTTP 503) without counting a wrong PIN; deny still works and it recovers by itself. All four `ALTRON_ALLOW_*`
  switches also read OFF (`capabilities.settings_error()` is the reason shown by tools, `/settings` and the `env_unreadable` health
  issue), and a running camera stops with a HUD toast saying how to restart it (it never restarts by itself). A missing `.env` still means ON.
- **S5 approvals (PIN):** with `APPROVAL_PIN_HASH` set, approval needs the PIN (HUD `/config/pin`
  and `/approve`, or Telegram reply). Only the hash is stored; never log or echo the PIN.
- **S5 approvals:** non-blocking `ApprovalManager`, resolved from the HUD (token) or a
  Telegram inline keyboard (owner chat and user only). Bound to an args hash, single use,
  expiring. Voice can never approve.
- **S6 Wi-Fi passwords:** the user may view them, but `wifi_get_password` never puts the password
  in a tool result (it goes to the cloud model, TTS, history and Telegram). It is handed to the HUD
  once via `src/services/secret_reveal.py` and `POST /reveal`, and copied to the clipboard for 30 s.
  `wifi_vault.json` values are DPAPI-encrypted and the file is a sensitive path.
- **S6 secrets:** never log or return tokens or keys (`redact_secrets`). `.env` values are
  quoted on write. A failed `.env` write raises an error and is never swallowed.
- **S7 command execution:** no `shell=True`. Resolve executables with `shutil.which` and
  pass argument lists.
- **S6 step logs and Telegram:** `main._log_step` logs a tool result as name + ok/failed only, `main._log_reply` logs a reply as source + length, and a pending approval is logged as what it can do. A crash is logged with `log.crash_site()`, because its message can quote private text. Commands the user types or says are still logged. Uploaded file names are redacted (`_safe_name`). `send_telegram_message` redacts the
  whole text before splitting it, and `_safe_caption` redacts photo/file captions before cutting them; `send_ephemeral_secret`
  (a Wi-Fi password the owner asked for) is the one deliberate exception.
- **S8 runtime files:** everything mutable goes in `~/.ai-desktop-assistant/` (see above). Read JSON state through
  `src/storage/state_files.read_json_state` (corrupt: kept as `<name>.corrupt-<epoch>`; locked: raises, never overwritten).
  "Forget" (`AgentExecutor.clear_history`) also deletes the kept `conversation_history.json.corrupt-*` copies and `conversations_archive.jsonl`
  with its older copy `.jsonl.1` (rotated at 5 MB); it does not touch `ultron.log` or chat rows in `assistant.db`.
  Only "forget everything" / "انس كل شيء" (`FORGET_ALL`, `everything=True`) also deletes `profile.md` and `habits.json`; `routines.json` and `recipes.json` always stay.

## Auto model routing
`ALTRON_AUTO_ROUTE` (default `false`) enables Haiku/Sonnet routing per turn for the Anthropic provider (L2 -> fast model, L3 -> primary);
`ALTRON_AUTO_ROUTE_DEMOTE_AFTER` (default `3`) is how many consecutive L2 turns demote back to the fast model. `set_active_model`
pins the model (`AIClient.manual_model`) over auto-routing until the next `update_config(model=...)`.
`ModelRouter.route()` (`src/services/model_router.py`) is the only place a turn's model is picked: it maps the classifier's reason
to a task (local, chat, coding, research, analysis; chat -> fast model, the rest -> primary) and counts the L2 turns. The executor
calls it exactly once per new turn (`_route_turn`); a bare `AIClient` always uses its own model.

## Prompt cache inside a turn
Every model call of a turn, also after an approval, must start with the bytes of the call before it. So memory, summary and state blocks are written
into the in-RAM messages once (`_process_unlocked`), never per call and never into stored history. Only the newest look at the screen is kept
(`Message.once_replaced` is what an older one becomes). `_mark_messages()` puts the fourth and last cache breakpoint before the newest picture.
`tests/test_context_growth.py` checks this. The summary side call (`haiku_summarizer`) has its own short prompt, so it never reads the cache.

## Provider fallback
In `ModelRouter`, per request, only for an outage (connection error, stream error, or a status in `RETRYABLE_HTTP`), in this order:
1. the other Claude model: only when Anthropic answered with an error, `ALTRON_AUTO_ROUTE` is on and no model is pinned;
2. `AI_FALLBACK_PROVIDER` (default empty = off; anthropic/openai/gemini/ollama/custom), with that provider's own key and model.
   Read by `configure()`: at startup and on a HUD save. A saved key alone never enables it.

Keep these guards: never from a local (loopback) model to a cloud provider; never on a bad key or bad request; never after a cancel
(`AgentExecutor.cancel()` forwards to the router) or once reply text has streamed; over `ALTRON_DAILY_BUDGET_USD` (`BudgetError`, which the
router also catches) only a local provider. If every fallback fails, the first error is raised.

The rolling conversation summary is written by Claude, so `main.summarizer_for()` turns it off (`memory.summarizer = None`, nothing is
queued) while any other provider is active. Call it again after every `router.configure()`.

## Prompt constraint
`prompts/system_prompt.txt` must stay under **6900 characters** (a test enforces it; the cap covers that file only, the embedded `AgentExecutor.SYSTEM_PROMPT` is ~10,225 chars). Trim wording
before adding rules, and keep the password and compound-request rules intact (tests check them).

## Tests
- Current status: **3763 passed, 7 skipped** (full suite in a checkout without a build, run 2027-01-02; five of the skips are the built-output checks) (clean under `pytest -W error`) (`tests/` plus `test_agent.py`). Release 1.0.0 (see `CHANGELOG.md`). The five built-output checks in `tests/test_release_packaging.py` run only after `python build_exe.py` (they skip in CI). `test_pin_settings.py` failed
  once in a full run and passed on rerun, so treat it as possibly order-dependent.
- Run `pytest -p no:cacheprovider` from the project root. `pytest.ini` limits collection to
  `tests/` and `test_agent.py` and disables the cache provider, so no `.pytest_cache/`
  lands in OneDrive.
- Tests must set `ALTRON_DATA_DIR` to a temp dir when they touch runtime files. They must
  never touch the real `.env`, network or data dir. Check log output with `caplog`,
  not `capsys`.
- CI (`.github/workflows/ci.yml`, Windows, Python 3.13) runs `ruff check --isolated --select E9,F63,F7,F82 .`, then
  `python -W error -m pytest -p no:cacheprovider -q`. A clean checkout has no built `.exe`, so the five built-output checks skip too:
  3714 passed, 12 skipped on `main` at 4089dea (run 2026-12-30).

## Codebase Knowledge Graph (Graphify)
This project maintains a codebase knowledge graph in `graphify-out/` (`GRAPH_REPORT.md`, `graph.json`).
- For architectural queries, component boundaries, god nodes, import cycles, and cross-module interactions, read `graphify-out/GRAPH_REPORT.md` first before performing broad raw file searches.
- Do not run `/graphify` via LLM unless explicitly asked; refresh locally when needed via `$env:GRAPHIFY_BACKEND="none"; graphify .`.