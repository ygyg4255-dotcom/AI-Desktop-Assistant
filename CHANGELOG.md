# Changelog

All notable changes to Ultron. The version lives in one place: `src/config/version.py`.

## [Unreleased]

### Added (2027-01-02: move a window to another virtual desktop)
- New tool `move_window_to_desktop`: moves an open window of the desktop that is shown to another one, through Windows' own Task View (it opens for about a
  second). It works in any display language and without the mouse, and is done only when Windows says that the window is on the other desktop.
- It refuses, before anything is moved, when two windows on that desktop have the same title, the menu is not as expected, or the mouse or keyboard is in use. It never
  tries again by itself. A window of another desktop has to be shown first ("switch to desktop 2").
- It is off when Keyboard access is off, asks first after untrusted content was read, and cannot be used in a schedule or a watch rule. Titles of other
  windows are never returned or logged.

### Added (2026-12-30: add and close virtual desktops)
- New tool `create_desktop`: adds a virtual desktop with Windows' own shortcut and reports the number of desktops Windows counts afterwards.
- New tool `close_desktop`: closes a desktop by its number. It asks first when windows are open on it (they stay open and move to the desktop next to it),
  and refuses the last desktop and a number that does not exist. Nothing is closed unless Windows really shows that desktop.
- Both are off when Keyboard access is off in the settings.

### Changed (2026-12-30: add and close virtual desktops)
- `gui_hotkey` asks before Ctrl+Win+F4, because it closes the desktop that is shown.

### Added (2026-12-30: virtual desktops)
- New tool `workspace_status`: the current virtual desktop and how many there are, the active window, the open and minimized windows of every desktop, and
  apps hidden in the tray. It is read from Windows only when asked, without a picture. Titles are redacted, never logged, and count as untrusted.
- New tool `switch_desktop`: goes to a desktop by its number and reports the one Windows really shows afterwards. "Switch to desktop 2" /
  "انتقل الى سطح المكتب 2" works at once, without the AI. A recipe keeps this step.

### Changed (2026-12-30: window titles)
- The window list of `window_control` counts as untrusted, because a web page chooses its own title: an action after it in the same request asks first.
  Naming a window directly ("minimize Notepad") does not.

### Fixed (2026-12-30: screen capture)
- `capture_and_inspect_screen` listed windows of other virtual desktops and suspended apps as open on the screen.
- After an approved screenshot, the title of the window in front was kept in the saved conversation history.

### Added (2026-12-30: recipes)
- "Save that as X" / "احفظ ذلك باسم X" keeps the exact steps that worked in the last task (`recipes.json`), and "run my recipe X" does them again. Saving
  always asks, with every step on the card. A card too long for Telegram, or with a command in it, can only be approved in the HUD. A name that is in use is refused:
  delete the old recipe first.
- Running a recipe never bypasses a permission: Ultron makes every call again and each one passes the usual checks. Steps with a secret and mouse clicks
  or scrolling are refused. A recipe cannot be the action of a watch rule or a scheduled task.
- The Memories window has a Recipes tab: see the steps, delete a recipe. "Forget everything" keeps recipes and routines.

### Fixed (2026-12-30: follow-ups)
- The Telegram card for repeating an email or WhatsApp message that timed out now says that the last try may already have worked. Only the chat said it.
- A watch rule that crashed wrote the error's text to `ultron.log`, which can quote a file or a window title. Now the log gets the type and place only.
- `screen_find` also notices text that another window covers when only OCR can read the app, and says to bring the window to the front.
- `build_exe.py` lists the Windows OCR modules.

### Added (2026-12-30: local screen search)
- New tool `screen_find`: finds a button or text in the active window on this PC, free and usually in a fraction of a second, instead of sending a
  picture to the AI. It asks Windows UI Automation first and reads the window with Windows OCR (English and Arabic) when that finds nothing.
- Nothing is written to disk or logged, password fields are skipped, and what it reads counts as untrusted, so the click after it still asks.
- At most 5 pictures of the screen go to the AI per request.

### Changed (2026-12-30: self-correction)
- A failed step may be corrected, but not repeated without end: the request stops when one tool failed in 3 replies without a success
  in between, or after 5 replies with a failure.
- A message or upload that timed out may have been sent. Repeating it now asks first and says so. A refused action is not tried in another way.
- "Cancel" also stops the calls still waiting in the same reply. Crashes are logged with their type and place, never with their text.

### Added (2026-12-29: memory manager)
- The HUD's Memories window now shows facts and preferences, the profile, habits and routines, each with inline edit and a two-click delete.
  Editing changes only that item, and an item that changed in the meantime is left alone. Text that looks like a secret is refused, also when adding.
- Facts show when and where they came from (chat, HUD or automatic; "unknown" for older ones). `memory.db` gets a `source` column on first use.

### Changed (2026-12-29: "forget everything")
- "Forget everything" (now also "انس كل شيء") also deletes the profile and habits. Routines stay. "Clear memory", "clear history" and
  "forget the last session" keep the profile and habits, as before.
- It no longer says "Done" when the saved memories could not be cleared.

### Added (2026-12-28: watch rules)
- "When X happens, do Y": Ultron can watch a window, the screen, a program, a file, the battery or a timer in the background and then notify
  you, or run a list of actions. New tools: `create_rule`, `start_watch` (only notifies), `list_rules`, `toggle_rule`, `delete_rule`.
  "راقب الجلسة وأعلمني عندما تنتهي", "watch VS Code and shut down the PC when Claude Code finishes".
- Checks are local and free. The AI looks at one picture only when the condition is a sentence and the screen has changed and settled again: at
  most once a minute and 10 times per rule. Pictures stay in memory. A window is also seen while others cover it, not while it is minimized.
- Anything that needs approval is approved when the rule is created, on one card that lists every step, and cannot change afterwards.
  Shutdown, restart and sleep always ask, warn on Telegram first and then count down 60 seconds. "cancel r1" stops them without the AI service.
- At most 5 active rules. They are kept in memory only: a restart forgets them. Reaching the time limit never runs an action.

### Fixed (2026-12-28: "when ..." requests)
- "Mute the volume when chrome closes" muted it at once, and "minimize chrome when ..." minimized it. Such requests now go to the model.

### Changed (2026-12-28: island)
- The island is wider and its text larger. A message you have read is hidden with the island and shown again with it, until a newer one replaces it.

### Added (2026-12-27: window control)
- `window_control` can read a window's position and size, move or resize it to exact pixels, and put it back where it was before Ultron
  changed it. "صغرها قليلا" had no tool before, so Ultron offered to drag the window with the mouse.
- Every move, resize, snap and swap is read back from Windows. A window that did not change, or only partly did, is reported as such with its real
  position, and one that was already there is not reported as moved. Before, snap and swap always answered "done".

### Fixed (2026-12-27: window control and context size)
- Focusing a maximized window shrank it. Focus now only restores a minimized window.
- "صغر النافذة قليلا" / "a bit to the right" minimized or snapped the window. It now goes to the model as a size or distance.
- Steps of Telegram commands and of requests resumed after an approval were missing from `ultron.log`.
- Each model call of a turn wrote its whole context to the prompt cache again, and a chain of approved steps kept every old look at the screen.
  Calls now start with the same text as the one before, and only the newest look is kept.
- The background conversation summary was cut off or empty (its 220-token limit includes the model's thinking) and was then retried on every message.

### Fixed (2026-12-27: follow-ups about the screen)
- "بماذا اجاب" / "what did it reply" opened WhatsApp and read the latest chat. A question that names no contact now goes to the model, and when the
  screen was used in the last 15 minutes Ultron looks at it first, silently, and answers from the picture.
- "قم بذلك" / "نفذ تلك الخطوات" / "yes" after a reply about the screen explained the same steps again instead of doing them. That reply is not kept in
  history, so the model did not know the steps, and it was told to repeat the earlier question. Now it gets the steps and a fresh look at once, and
  is told to act. The steps came from the screen, so each action still asks for approval as before.

### Changed (2026-12-27: Ultron checks the screen itself)
- After a click, typed text, shortcut or scroll, Ultron compares the window in front before and after (up to 2.8 seconds), then looks at the
  screen once, silently, before it answers. It confirms in one sentence or says what did not change. It no longer describes the screen unless asked.
- When nothing changed, a click, typed text or scroll counts as failed, and the same input is not sent a second time. A reply that hides this
  gets a correction.
- Looking needs no approval, also after untrusted content was read. Sending the picture to Telegram still does, and what a look shows is still
  untrusted: the next action asks as before.
- `capture_and_inspect_screen` sends to Telegram only when asked (it did so by default) and leaves no file. Screenshots used to be kept in
  `~/.ai-desktop-assistant/screenshots`; the ones already there are not deleted.
- Apps without a known process name (Spotify, WhatsApp, Settings...) were always reported as opened. Now a window has to appear.
- An approved click, text or shortcut now continues the request, so its result is checked too.
- A model that cannot see pictures no longer ends the request with an error: it goes on without them, and the reply says the result is not confirmed.
- The mouse and keyboard tools and paste refuse to act while a Windows password or administrator prompt has the focus.

### Changed (2026-12-25: island)
- The island has no eyes any more. At rest it is a slim black bar; expanded it is a slim pill with
  four small bars on the left that follow the microphone, and a Settings button on the right.
- Replies, reminders, alerts and approval requests show their full text on the island, which grows downward to fit. A text taller than 90% of
  the screen scrolls with the mouse wheel. This includes replies to commands sent from Telegram.
- The island is black with light gray content in every state. The blue, green, amber and red tints are gone, and emoji are gray.
- A click on the island expands or collapses it (hovering no longer does). A click elsewhere collapses it unless a message is waiting.
- Only the Settings button opens the HUD. Before, any click on the island did.
- A message keeps the island expanded until you click it (an alert used to vanish after 2.5 seconds). A new reply replaces the last one, but
  not an alert or an approval request. An approval also clears when it is answered in the HUD or Telegram.

### Fixed (2026-12-25: island)
- A pending approval or a failed turn showed as a green "done" on the island. It now shows the question, or that the request failed.
- A request that failed on an unexpected error left no message at all. Now the chat and the island say so.
- The island did not show reminders, nor a configuration error found at startup.
- A quick touchpad tap outside the HUD popup could go unnoticed.

### Changed (2026-12-25: battery alerts)
- Battery alerts are saved and survive a restart (they were lost silently before). A level crossed while Ultron was off is reported after it starts.
- `set_battery_alert`, `list_battery_alerts` and `cancel_battery_alert` replace `battery_alert`. An alert can repeat, with one notice per crossing.
- An alert set when the battery is already past the level waits for the next crossing instead of firing at once.
- Ultron no longer says a battery alert is active when none is saved: the sentence is replaced with what is really saved.

### Changed (2026-12-25: HUD rebuilt around a 3D core)
- The HUD has a new layout and a rotating 3D core with orbital rings (WebGL, or a 2D canvas when WebGL is not available). The popup window,
  the island and Alt+R work as before.
- New: GPU load, network speed, temperature, response time, voice in use, notifications, scheduled tasks, and conversation search with
  Today / This Week / Archive tabs. The mic button does the same as Alt+R.

### Fixed (2026-12-25)
- The CPU gauge always showed 0%.
- "CPU Temp" was the clock speed divided by 100. It is now the temperature Windows reports, or "--".
- Every chat message showed the current time instead of its own, and the voice name was fixed text.
- The HUD kept animating while its window was hidden.
- The approval card stayed on screen after you approved or denied the last request.
- The first notification after opening the HUD was never shown.

### Fixed (2026-12-24: v1.0.0-hardened audit, blocking items)
- Renaming a folder is no longer reported as a failed move.
- Over the daily budget, a local `AI_FALLBACK_PROVIDER` answers instead of the turn failing; no paid model is tried.
- With a provider other than Anthropic, old chat text is no longer sent to Claude for the rolling summary (so there is no summary then).
- A request that reaches the step limit or is cancelled says it is unfinished and lists what was done, instead of "completed".
- The approval text for a file move or copy says when it replaces an existing file.

### Security and reliability (2026-12-23: audit 4, H3/M1/M4/M5/L5)
- A second Ultron now exits at once (named Windows mutex) instead of competing for the HUD port, Alt+R and Telegram polling.
- `.env` is written atomically. If it exists but cannot be read, approvals and PIN-gated settings are refused until it is
  readable again; no wrong-PIN attempt is counted.
- `ultron.log` records HUD/voice tool results as tool name + ok/failed, no longer the output. Telegram messages sent through
  `send_telegram_message` are redacted before they are split.
- A corrupt `scheduler.db`, `reminders.json`, `usage_stats.json`, `habits.json` or `routines.json` is kept as
  `<name>.corrupt-<epoch>` instead of stopping startup or being overwritten. A merely locked file is left alone.
- While `.env` cannot be read, the Camera, Microphone, Files and Keyboard switches are OFF (they used to fall back to ON), a running
  camera stops, and the tools, HUD status and settings page say why. They return to the saved values by themselves.
- Photo and file captions sent to Telegram are redacted before they are cut to length. A Wi-Fi password you ask for is still delivered.
- A locked `notes.json` is reported and never overwritten. A corrupt `conversation_history.json` is kept as
  `.corrupt-<epoch>` before it is replaced; "forget" deletes those copies too.
- `ALTRON_DAILY_BUDGET_USD` is now a hard daily cap: new paid AI calls are refused once today's estimated spend reaches it (it only
  warned before). Ollama stays free; Groq speech and Claude Code are not counted.
- Prices follow the Anthropic and OpenAI pages read on 2026-12-23, including the higher haiku-5-5 rate above 100,000 prompt tokens.
  `gemini-2.5-flash` had no published row to verify, so it uses an assumed rate.
- Speech goes to Groq only after the wake word is heard on this PC, or after Alt+R. "Altron" is accepted as the wake word again.
- `conversations_archive.jsonl` rotates at 5 MB (one older copy), and "forget everything" deletes both.
- Approval prompts and Telegram file names are redacted. `ultron.log` keeps the length of a reply and what a pending command can do,
  not their text; the HUD card's details now show the full command (they were cut at 300 characters).
- When an unreadable `.env` stops the camera, the HUD says why and how to start it again. It never restarts by itself.
- Tests: 2796 passing (164 new in `tests/test_audit4_hardening.py` and `tests/test_audit4_closeout.py`).

### Added (2026-12-18: complexity classifier, turn KPIs, research tool)
- **Shadow complexity classifier** (`src/agent/complexity.py`): every new turn is labelled L1 (local intent),
  L2 (default) or L3 (compound, 2+ tool packs or the coding pack, a URL or attachment, research verbs in English
  or Arabic, or a thread deeper than 16 messages). Pure and deterministic, no model call. The label is logged
  (`Turn <id> level=Lx`) and recorded only; nothing acts on it yet.
- **Per-turn cost and latency tracker** (`src/services/usage_tracker.py`): alongside the daily per-model totals,
  each turn now appends a record to `usage_stats.json` (level, model, origin, tokens, estimated cost, tool
  successes and failures, first-try recovery, unnecessary-escalation flag, and voice latency from end of speech
  recognition to the first spoken sentence), capped at the last 2000 turns. `summarize_turns(days)` reports the
  6 baseline KPIs. Tracking never raises into a reply.
- **`research` tool** (`src/agent/tools/web.py`): one call searches, fetches up to 5 pages (default 3) through
  the SSRF-safe fetcher and summarizes them in an isolated, tool-less, history-free fast-model sub-call that must
  return JSON with a summary, claims and sources. Claims may cite only fetched URLs, raw page text never reaches
  the main model, and the result taints the turn. SAFE tier, in the `browser` tool pack. **It always calls
  Anthropic**, even when chat has been switched to another provider.
- Tests: 2423 passing.

### Fixed (window_close self-protection)
- `window_close` may now close unrelated sibling windows of a multi-window ancestor app (e.g. a "Welcome" VS Code
  window). Still refused: Ultron's own windows, an ancestor's only window, and the ancestor's host window (Ultron's
  console, the foreground window, or one titled with the workspace folder). `app_close` still blocks every ancestor PID.
- Tests: 2025 passing (5 new in `tests/test_batch2_command_exec.py`).

### Fixed (Telegram on mobile hotspots)
- Root cause measured live: the hotspot drops ~half of NEW TCP connects to `api.telegram.org` (IPv6 was not involved);
  an established connection answers in ~0.1 s. All Telegram HTTP (JSON and file uploads) now uses one pooled keep-alive
  `requests.Session`, IPv4 only, 2 s connect timeout with 6 connect retries (safe: nothing was sent).
- `sendChatAction`: 3 s timeout, skipped while another is in flight.
- `sendMessage`: 10 s per attempt, 2 retries (0.5 s, 1.5 s) on timeout/network errors; HTTP errors are not retried.
- `getUpdates`: 10 s long-poll with a 15 s socket timeout; polling backoff shortened to 1/2/5/15 s.
- Tests: 2020 passing (8 new in `tests/test_telegram_mobile_network.py`).

### Security (audit batch 5)
- Closes the remaining findings in `SECURITY_AUDIT_REPORT_2.md`: approval cards strip bidi and
  zero-width characters and show the head and tail of long commands; email approval cards sanitize
  To and Subject; SSRF and redaction gaps are closed (Basic-auth and quoted inline credentials).
- Browser tabs: private tabs are refused before activation; search-result URLs may be fetched.
- `app_close` can close apps Ultron launched. Ultron's own helpers (python, py, piper, altron) stay
  protected by name, so an unrelated `python.exe` can no longer be closed through Ultron.

### HUD
- Dynamic Island rebuilt on one fixed 260x54 translucent canvas (the window never resizes while
  animating). The black island is painted inside it: 150x36 at rest, spring expansion (response 0.5,
  damping 0.72, 1/240 s substeps, timer stops when settled) and a 340 ms bezier collapse. Hover is a
  tight 210x54 with eyes only and is the single expanded size for hover, finished, approval and error (no width jumps between them). The island is strictly eyes-only: no text in any state (no Finished / Approval / Error / Ready labels, no fade-in, no sliding eyes). Eyes stay centered
  and scale with the animated island. Bottom Alert Wash per state, finished holds 5 s, error 8 s, and a
  minimum show time prevents flicker. Click-through uses `setMask`, so clicks outside the island fall through.
  Eye colours are unchanged (white, blue, green, amber, red).

### Tests
- 2,012 fast-suite tests pass under `pytest -W error`.

## [1.0.0] - 2026-12-01

First stable release. It rolls up the stability work in Stages 1 to 5 and the P1 security fixes.

### Security (fail-closed)
- **Tool tiers:** `whatsapp_send` is dangerous and needs approval on every call. Read-only and
  display tools (`clipboard_manager`, `capture_and_inspect_screen`, `whatsapp_read`, window and icon
  placement) are classified explicitly instead of falling through.
- **One permission gate everywhere:** the text and JSON tool fallbacks go through the same gate as
  native tool calls.
- **Untrusted-content gate:** after email, a web page or a browser tab is read in a turn, most tools
  ask again. Read-only tools that are exempt stay exempt.
- **Telegram owner check:** a message counts only if both the chat ID and the sender ID match.
  Channel posts are ignored. A negative (group) chat ID needs `TELEGRAM_OWNER_USER_ID`, or polling
  refuses to start.
- **Approval PIN fails closed:** a broken PIN check never approves. The PIN iteration count is capped
  at 10,000,000.
- **Redaction:** inline credentials are removed from memory, SQLite tool I/O and logs.
- **Ephemeral Wi-Fi reveal:** a Wi-Fi password goes to the owner's private Telegram chat for 60
  seconds, then is deleted. It never reaches the model, TTS or history.

### Memory and prompt-injection defense
- Memory supersede and relevance filtering, so stale facts stop being repeated.
- Tool output and fetched content are wrapped as untrusted data.

### Reliability and recovery
- Agent turns are serialized. SQLite access is locked, and every connection is closed.
- Failure recovery and per-step outcome reporting in the executor.
- **Post-action verification** for file, app and window tools, so "done" means the change was seen.
- **Windows Known Folders:** Desktop, Documents, Downloads, Pictures, Music and Videos resolve to one
  real folder for every file tool, including OneDrive-redirected ones.
- **AI provider outages:** connection errors, timeouts, 429/5xx responses, bad keys and malformed
  replies end the turn with a clear English or Arabic message. The turn lock is released and the HUD
  returns to idle. Transient errors are retried with a shared policy.
- **SQLite:** 10-second busy timeout, an integrity check at startup, and a corrupt database is moved
  aside to `assistant.db.corrupt-<timestamp>` before a fresh one is created.
- A crashing tool fails its own step, not the whole turn.
- Gmail re-auth hints. Telegram `update_id` de-duplication with backoff. Camera frame errors reported.

### HUD, status and diagnostics
- HUD phase and channel are shown for every turn. Approval metadata includes the plain-language
  preview.
- Service health (AI, camera, Gmail, Telegram) is shown live.
- First-run diagnostics are bilingual (English and Arabic) and never print secrets.
- The version is logged at startup (`Starting Ultron 1.0.0`) and returned by `/status`.

### Packaging
- `build_exe.py` builds a PyInstaller onedir bundle with the HUD assets and the system prompt. The
  build writes a `VERSION` file beside the exe.
- `tests/test_release_packaging.py` checks version consistency, that no secret or personal file is in
  the build, and that the HUD and prompt assets are bundled.

### Known limitations
- A raw-code fallback path can still move a window without the permission gate. This is not yet fixed.
- Telegram command text is logged at INFO level.
- Live services (Telegram polling, Gmail) were tested under simulated outages, not against the live
  services.

## Earlier history
Development before 1.0.0 is in the git history (`git log`), from the first Flask HUD and voice
prototype through the multi-provider `ModelRouter`, the Gmail, Steam and Artcraft integrations, and
the staged security audit.
