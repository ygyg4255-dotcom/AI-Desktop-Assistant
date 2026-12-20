# Changelog

All notable changes to Altron. The version lives in one place: `src/config/version.py`.

## [Unreleased]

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
- Tests: 2408 passing.

### Fixed (window_close self-protection)
- `window_close` may now close unrelated sibling windows of a multi-window ancestor app (e.g. a "Welcome" VS Code
  window). Still refused: Altron's own windows, an ancestor's only window, and the ancestor's host window (Altron's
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
- `app_close` can close apps Altron launched. Altron's own helpers (python, py, piper, altron) stay
  protected by name, so an unrelated `python.exe` can no longer be closed through Altron.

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
- The version is logged at startup (`Starting Altron 1.0.0`) and returned by `/status`.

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
