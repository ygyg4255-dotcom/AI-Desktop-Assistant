# Altron Security Audit Report 3 (re-audit after report 2)

- **Target:** HEAD `60a1935`, clean worktree. Changes since the prior baseline: 14 commits after `0fbf56d`, 46 files, +2771/-635 in the target paths.
- **Prior report:** `SECURITY_AUDIT_REPORT_2.md` as committed in `3754a9d` (later deleted from the tree). The file `SECURITY_AUDIT_REPORT-1.md` named in the request does not exist; this was confirmed with the user. That report defines only R-1..R-4. There is no R-5..R-8.
- **Date:** 2026-12-16
- **Method:** static review by 2 independent read-only reviewer agents. (A) every surface added or changed since `0fbf56d`. (B) every prior ID re-checked against current source with bypass attempts. Both ran small `python -I` probes of pure functions with dummy input and a temporary `ALTRON_DATA_DIR`. No live app, network, `.env`, Telegram or browser was touched. No application code was modified.
- **Profile:** standard, whole-target, re-audit. The skill's `findings.json`, coverage ledger and validators were not produced.
- **Caveat:** line numbers and probe results come from the reviewers and were not re-run by me. Re-confirm before fixing. Reviewer A did not have the prior report and numbered from N-18 without de-duplicating; I checked its items against the prior N-1..N-17 and none repeat one. Reviewer B numbered from N-30.

## Remediation update (HEAD `888d194`, 2026-12-17)

Fixed in `298127a` with regression tests (suite: 2294 passed, clean under `-W error`):

| ID | Status | Note |
|---|---|---|
| N-30 | Fixed | Prompt goes via stdin for `.cmd`/`.bat` shims |
| N-18 | Fixed | `file_copy` runs the write-trigger and persistence checks |
| N-19 | Fixed | `file_open` risky-extension list widened |
| R-2 / N-32 | Fixed | Quoted paths are checked against sensitive paths |
| N-31 | Partly fixed | See the 2026-12-23 table |

## Status re-check (2026-12-23, `b2d88d6` plus uncommitted audit-4 changes)

This table replaces the earlier "still open" list. "Probed" means the decision function was called with the report's own examples; nothing was executed. "Read" means checked in the source only. The findings further down are the original text, kept as history.

| ID | Status | Evidence |
|---|---|---|
| R-2 / N-32 | Closed | Probed: the quoted browser-cookie path asks |
| R-3 | Closed | Probed: `git-bash`, `OpenConsole`, `ubuntu`, `alacritty`, `mintty`, `powershell7`, `pwsh-preview` all ask |
| R-4 | Closed | Probed: typing plus Enter asks for `ubuntu`, `alacritty`, `mintty`, `powershell_ise` and VS Code (`Code.exe`) |
| N-18 | Closed | Probed: copying a `.pth` file into `site-packages` asks |
| N-20 | Closed | Probed: the three `adb` examples ask |
| N-22 | Closed | Read: only the real PIN, or a PIN-length message containing a digit, is swallowed (`TelegramApprovalBridge.handle_message`) |
| N-25 | Closed (snapshot) | Read: the snapshot is deleted after upload (`lockdown_service._on_input`). Arming without approval is by design |
| N-33 | Closed | Read: partial Start-menu matches need whole words, and the resolved name must pass the shell check (`apps._lookup_start_app`) |
| N-31 | **Partly open** | Probed: `$env:`, `gci env:`, `GetEnvironmentVariables` and `set` ask, but `echo %NAME%` with `shell="cmd"` runs without asking. Known key and token shapes are redacted from the output; `APPROVAL_PIN_HASH` is not |
| N-21 / N-34 | **Open** | Read: the phone remote still uses `http://` with the token in the URL (`ui_server.py`, `remote_qr_route`). It is reachable only while `ALTRON_REMOTE_ENABLED` is on |
| N-23 | **Partly open** | Read: `requirements.lock` has hashes and CI enforces them; the README still installs the unpinned `requirements.txt` |
| N-24 | **Partly open** | Probed: `update_user_profile` shows its text; `log_habit` still shows only "Run log_habit" |
| N-4 | **Open (residual)** | Probed: `file_search`, `file_list` and `window_control` results do not mark the turn untrusted |
| N-17 | **Open (residual)** | Probed: `password: my secret pw` leaves "secret pw"; `pass phrase: hunter2` is not redacted |
| N-1 | Open, accepted | Probed: Ultron's own browser child can be closed by PID. Not a privilege boundary |
| N-3 | Open, accepted | Read: a query-less URL from a web search is fetched without asking when nothing private was read in the turn |
| NAT64 | Needs validation | Probed: `64:ff9b::7f00:1` counts as public. It matters only on a network that translates that prefix |

N-9 and N-13 were not re-checked.

## Status of the prior findings

| ID | Status | Note |
|---|---|---|
| R-1 | Closed | Terminal ask-list now covers every command listed in report 2 |
| R-2 | **Partial** | Unquoted sensitive paths ask; quoted paths with spaces bypass: N-32 |
| R-3 | **Partial (mostly closed)** | `_SHELL_APPS` extended; `git-bash`, `OpenConsole`, `ubuntu`, `alacritty`, `mintty`, `powershell7` still pass; Start-menu substring route: N-33 |
| R-4 | **Partial (mostly closed)** | Foreground process check added; `ubuntu`, `alacritty`, `mintty`, `powershell_ise`, VS Code terminal still pass |
| H-1 | Closed | Terminal output now marks the turn untrusted; residual: N-4 |
| H-2 | Closed | Residual: N-3 |
| M-1 | **Partial** | R-1 closed, R-2 partial; new env-secret route: N-31 |
| M-2 | **Partial** | Same as R-3 and R-4 |
| M-3 | Closed | |
| M-4 | Closed | |
| M-5 | Closed | Token no longer served; browser path uses a single-use `/session` nonce |
| M-6 | Closed | |
| M-7 | Closed | `private_target_error` now runs on save and on every call; redirects blocked |
| M-8 | Closed | |
| M-9 | Cannot verify | `clipboard_manager` masking not re-read |
| L-1 | Closed | |
| L-2 | Closed | New gap in `file_copy`: N-18 |
| L-3 | Closed | By reading |
| L-4 | Closed | Head 190 plus tail 90 with "+N more" |
| L-5 | Closed | Per-navigation route guard plus post-load check |
| L-6 | Closed | |
| L-7 | Closed | |
| L-8 | Cannot verify | Not re-checked |
| L-9 | Closed | |
| L-10 | Closed | |
| L-11 | Cannot verify | Not re-checked |
| L-12 | Closed | 600 s TTL on `_resume_ctx`; `_run_lock` held in `run_approved` |
| NV-1 | **Partial, regressed** | Project path validated, prompt is not: N-30 |
| NV-2 | Closed | Recipient passed by env var; other PowerShell sites checked |

No Critical or High issue was found. Everything below is Medium or Low.

## Remaining issues (prior findings not fully closed)

### R-2. Low-Medium: sensitive-path check on terminal commands misses quoted paths with spaces
- **Where:** `src/agent/permissions.py:401,422` (`_ARG_SPLIT` splits on whitespace and quotes)
- **Confirmed by running (returns False, no ask):** `type "C:\Users\John Smith\AppData\Local\Google\Chrome\User Data\Default\Cookies"`, `type "...\User Data\Local State"`, `gc "...\Opera Software\Opera Stable\Login Data"`, `type '...\BraveSoftware\Brave-Browser\User Data\Default\Cookies'`.
- **Cause:** the path is split into `User` and `Data\Default\...`, so the `user data` directory rule never matches. `.ssh`, `.aws` and Firefox paths without spaces still ask.
- **Impact:** browser cookie and login databases readable through `terminal_execute` with no card.
- **Fix:** also run `is_sensitive_path` over quoted substrings (`"([^"]+)"|'([^']+)'`), or substring-match `user data`, `login data`, `local state`, `opera software` on the lowercased command. (Tracked below as N-32.)

### R-3. Low: `app_open` shell-name list still has gaps
- **Where:** `src/agent/permissions.py:430` (`_SHELL_APPS`)
- **Confirmed (returns False, auto-runs):** `git-bash` (hyphen is not a split character), `OpenConsole`, `ubuntu`, `alacritty`, `mintty`, `powershell7`, `pwsh-preview`. Not all were launched.
- **Fix:** add those names; split on `-` and `_` too.

### R-4. Low: `gui_type` shell-window detection still misses some terminals
- **Where:** `src/agent/permissions.py:453-471`
- **Issue:** with a `WindowsTerminal` foreground process, typing plus Enter now asks. Still False for `ubuntu`, `alacritty`, `mintty`, `powershell_ise` and a VS Code integrated terminal. The command regex still applies to the typed text.
- **Fix:** add those process names to the foreground check.

### N-30. Medium: NV-1 only half-fixed, command injection through the Claude Code prompt
- **Where:** `src/services/claude_code_service.py:61-70` (validates only the project path) and `:106-111` (`subprocess.run([binary, "-p", prompt, ...])`)
- **Confirmed by running (reviewer B, stub `claude.cmd` first on PATH):** `run_claude_code('x" & echo pwned> INJECTED.txt & "')` created `INJECTED.txt`. cmd.exe printed `'\""' is not recognized`, which shows the split.
- **Cause:** when `find_claude_binary()` returns an npm `claude.cmd`, Python runs it through `cmd.exe`. `list2cmdline` escapes `"` as `\"`, which `cmd.exe` does not understand, so `& | < > ^ % !` in the prompt run as shell commands.
- **Gate:** `claude_code_run` auto-runs for any Desktop project (`permissions.py:293-306`), so there is no approval card. Ordinary prompts such as "fix X & rebuild" trigger it by accident; a model steered by injected text can trigger it on purpose.
- **Limit:** needs the `claude.cmd` shim. A native `claude.exe` install is not affected.
- **Fix:** when `binary.lower().endswith((".cmd", ".bat"))`, send the prompt on stdin (`input=prompt`) instead of argv, or apply `_UNSAFE_NAME_CHARS` to the prompt. The `code.cmd` launch at `:140` has the same shape but its input is already validated.

## New issues introduced or found in this pass

### N-18. Medium: `file_copy` skips the write-trigger and persistence checks
- **Where:** `src/agent/tools/files.py:309` calls `needs_approval_file_copy` (`permissions.py`), which checks only `dst_exists`, `is_sensitive_path` and `_has_risky_extension`. It never calls `_is_write_trigger_path`, which `file_write` uses.
- **Confirmed by running (returns False):** destinations `...\Lib\site-packages\evil.pth`, a Startup-folder `a.rdp`, `.git\hooks\pre-commit`.
- **Attack path:** `file_write` creates a plain `.txt` (new file, no ask), then `file_copy` places it at a trigger location. `.pth` runs on the next Python start; a git hook on the next commit. Same class as L-2.
- **Limit:** after untrusted text is read in a turn, the taint gate (`executor.py:1269`) still asks, because `file_copy` is not taint-exempt.
- **Fix:** add `or _is_write_trigger_path(dst)` and `or _is_write_trigger_path(src)` in `needs_approval_file_copy`.

### N-19. Medium: `file_open` auto-opens many launchable types
- **Where:** `RISKY_OPEN_EXTENSIONS` in `src/agent/permissions.py`
- **Confirmed by running (returns False):** `.xll`, `.dll`, `.docm`, `.xlsm`, `.rdp`, `.chm`, `.theme`, `.settingcontent-ms`, `.scf`, `.search-ms`, `.appinstaller`, `.msix`, `.iso`, `.vhd`, `.diagcab`, `.gadget`, `.html`.
- **Impact:** `.xll` loads native code into Excel, `.chm` and `.settingcontent-ms` can run commands, `.rdp` connects to a server. Such a file can arrive through N-18 or an existing download.
- **Fix:** make the open list a superset of `_WRITE_TRIGGER_EXTENSIONS`, and add `.scf`, `.search-ms`, `.appinstaller`, `.appx`, `.msix`, `.msixbundle`, `.iso`, `.vhd`, `.vhdx`, `.diagcab`, `.xlsm`, `.dotm`, `.potm`, `.ppam`.

### N-20. Low: `terminal_execute` sidesteps the `phone_control` approval tier
- **Where:** `needs_approval_terminal_command` in `src/agent/permissions.py`
- **Confirmed by running (returns False):** `adb pull /sdcard/DCIM/a.jpg .`, `adb shell am start -a android.intent.action.CALL -d tel:123`, `adb shell input text hi`. `adb push ...\.ssh\id_rsa` and `adb shell reboot -p` do ask.
- **Impact:** phone file pulls, call intents and input injection without the approval `phone_control` requires.
- **Fix:** add `\badb\b` to `_TERMINAL_ASK`, or refuse the `adb` binary in the terminal tool.

### N-31. Low-Medium: terminal reads environment secrets without a card; output is not redacted
- **Confirmed by running (all return False, auto-run):** `$env:TELEGRAM_BOT_TOKEN`, `get-childitem env: | out-string`, `(gci env:).Value`, `[Environment]::GetEnvironmentVariables()`, `echo %ANTHROPIC_API_KEY%`, `set`.
- **Where:** `settings.py:224,385` copy saved keys and the Telegram token into `os.environ`; `files.py:456-465` returns stdout and stderr unredacted, so the text reaches the cloud model, history and the Telegram mirror.
- **Mitigation present:** the turn is marked untrusted afterward.
- **Fix:** `redact_secrets` on terminal stdout and stderr; add `env:`, `GetEnvironmentVariable` and a bare `set` to `_TERMINAL_ASK`.

### N-33. Low: `app_open` Start-menu partial match can reach a shell
- **Where:** `src/agent/tools/apps.py:53-81` (`_lookup_start_app`, `wanted in name`), `permissions.py:444`
- **By reading, not run:** `app_open("mmand")` passes `needs_approval_app_open`; the direct launch fails, then the Start-apps fallback resolves "Command Prompt" by substring. Typing into it still asks via `gui_type`. `Get-StartApps` was not run.
- **Fix:** exact match only, or run the shell-token check on the resolved Start-app name.

### N-21 / N-34. Low: phone remote sends token and PIN in cleartext over the LAN
- **Where:** `ui_server.py:155-163,340-380`, `ui/remote.html`, `remote_qr_route`. Both reviewers reported this independently.
- **Preconditions:** `ALTRON_REMOTE_ENABLED=true`, which binds `0.0.0.0` over plain HTTP.
- **Issue:** the remote token travels in the `/remote?token=` query string and the `X-Remote-Token` header; the PIN travels in clear through `/remote/approve`. A LAN sniffer can send `/remote/command` and, with the PIN, approve pending requests. `/remote/status` returns the last 30 log lines to any token holder.
- **Not exposed:** the HUD token, HUD API and static files stay loopback-only for LAN peers. No PIN set means the phone cannot approve (403, `no_pin`). A remote token alone never approves.
- **Fix:** document it in the QR modal and keep it opt-in; better, serve over TLS or a tunnel, or answer a server challenge with an HMAC.

### N-22. Low: the late-PIN swallow eats ordinary owner commands
- **Where:** `src/services/telegram_service.py`, `TelegramApprovalBridge.handle_message` (about lines 663-672)
- **Issue (by reading):** for 600 s after a PIN prompt, with nothing pending, any owner message with no space and 4-12 printable characters (`lock`, `mute`, `status`) is treated as a stray PIN, deleted from the chat, and answered "no approval pending". It never reaches the command handler. Availability only.
- **Fix:** swallow only on an exact `verify_pin` match.

### N-23. Low: `requirements.lock` is a full environment freeze with no hashes
- **Facts (by reading):** about 260 pinned packages, many unrelated to the app (`aider-install`, `ast-grep-cli`, `boto3`, `antlr4`, `altair`). No `--hash=` lines, no `--require-hashes`. CI installs `requirements-dev.txt` (`.github/workflows/ci.yml:13`) and the README points at `requirements.txt`, so the lock is not used for installs. No URL or VCS pins.
- **Fix:** regenerate from `requirements.txt` with `pip-compile --generate-hashes` and install with `--require-hashes`, or delete it.

### N-24. Info: approval previews for new SAFE memory tools hide their payload
- **Facts (by reading):** `update_user_profile`, `log_habit`, `search_conversation_archive` are SAFE and not taint-exempt. After untrusted reads they hit the generic taint prompt, and `describe_action` has no case for them, so the user sees only "Run update_user_profile". `update_user_profile` writes into the cached system prompt via `read_profile`.
- **Fix:** add a `describe_action` branch showing the first 120 characters of `text`; consider wrapping the profile as data in the prompt.

### N-25. Info: `lockdown_mode` arm runs without approval and leaves a snapshot on disk
- **Facts (by reading):** arm calls `LockWorkStation`, photographs the user and sends it to Telegram. Disarm asks. `lockdown_snapshot.jpg` stays in the runtime directory, which `is_sensitive_path` protects.
- **Fix:** delete the snapshot after upload.

### Residuals of prior items
- **N-1 (Low, still open):** `protected_process_reason("chrome", os.getpid())` returns empty (`permissions.py:517`), so `app_close(pid=...)` can kill Altron's own browser child. Not a privilege boundary.
- **N-3 (Low, partial):** a query-less URL from `web_search` results is vouched when no private data was read (`executor.py:1245`).
- **N-4 (Low-Medium, partial):** file names from `file_search`/`file_list` and `window_control` titles still do not mark the turn untrusted.
- **N-9 (Low, accepted):** lockout can be triggered deliberately by a token holder.
- **N-13 (Low, mostly closed):** residual is browser-side DNS rebinding and JS redirects after the route guard is removed. A 15 s `web_fetch` timeout is per socket operation, so a slow-drip server can hold a worker thread (reviewer B, Low).
- **N-17 (Low, partial):** unquoted multi-word values still leak (`password: my secret pw` becomes `<redacted> secret pw`); `pass phrase: hunter2` is not matched. Quoted values and `Authorization: Basic` are now redacted.
- **NEEDS VALIDATION (no severity):** the NAT64 prefix `64:ff9b::7f00:1` passes `_check_fetch_url`. Exploitable only on a NAT64 network; the missing fact is whether the user's network translates that prefix.

## Checked and sound

- **Gate integrity:** all 102 registry tools sit in exactly one tier and no tier entry lacks a tool. `Tool.run` strips `_` keys and takes `approved` only as a kwarg. Every CONDITIONAL/DANGEROUS handler accepts `approved`. A blanket allow is refused for non-SAFE tools. `needs_approval_phone` and `needs_approval_lockdown` fail closed on unknown input.
- **HUD server:** Host and Origin checks, token on all API paths, JSON-only POSTs and no CORS hold. `/session` is a single-use nonce compared in constant time. Without a token, `/status` returns 401; `/remote/command` without JSON returns 400; a foreign `Origin` returns 403. LAN peers get 403 on everything outside `_REMOTE_PATHS` (by reading, not run with `_REMOTE_ON=True`). The Telegram token is never returned by any GET.
- **`/remote/approve`:** requires a `pin` key, goes through the shared rate-limited `verify_pin_and_approve`, returns 503 with no approvals manager.
- **PIN and approvals:** one shared counter across Telegram, HUD and `/config/pin`; atomic under `_pin_lock` with a monotonic clock; approvals single use, expiring, bound to the args hash; voice excluded.
- **SSRF:** blocked `127.0.0.1`, `2130706433`, `0x7f.1`, `[::1]`, `[::ffff:127.0.0.1]`, `169.254.169.254`, `100.64.0.1`, `fd00::1`, `127.1`, `0177.0.0.1`, `localhost.`, `user@127.0.0.1`, `file:`, `ftp:`, 6to4. Connect-time IP pinning, per-redirect re-checks, no proxy, 2 MB cap.
- **Command execution:** no `shell=True` or `os.system` in `src`, `main.py` or `ui_server.py`. The adb surface is allow-listed (`_ADDR_RE`, `ipaddress`, `/sdcard/` only, `..` rejected, sensitive-path checks on push and pull). `routines.py` has no command step and re-validates at run time.
- **New files:** `pdf_render.py` (content HTML-escaped upstream, filename `Path(...).name` with `:` rejected, output must land on the Desktop); `startup.py` (PIN needed to enable); `hud_popup.py` (token in the URL fragment and child env only, `os.environ` of the main process not mutated, never logged); `build_exe.py` (bundles `ui`, `prompts`, `assets`, `.env.example`; not `.env`).
- **Front end:** `ui/remote.html` uses `textContent` only; `ui/app.js` escapes everything except one fixed prefix.
- **Path tricks:** `.ssh.`, `\\?\`, UNC and `//h/s/f` forms, `file_read` resolving before `is_sensitive_path`. The runtime `profile.md` and `conversations_archive.jsonl` are sensitive.

## Coverage and limitations

- Static review plus pure-function probes; nothing run against a live Altron, Telegram, Gmail or browser. LLM compliance with injected text was not measured.
- Not re-read: `clipboard_manager` (M-9), L-8, L-11. The original `SECURITY_AUDIT_REPORT.md` was unavailable, so H/M/L items were checked from report 2's descriptions.
- Not audited: `src/ui/island_panel.py` beyond grepping `Popen`/env, `dynamic_island.py`, `voice_service.py`, `audio_input.py`, `verifiers.py`, `memory.py` internals, `registry.py` schemas beyond tier assignment, `handle_file_open` internals beyond its permission check.
- Fullwidth-character bypasses: neither NTFS nor PowerShell folds them to ASCII, and no exploitable case was found; cmd.exe best-fit mapping was not tested.
- Git history was not scanned for old committed secrets. The test suite was not run.
- Two reviewers, single pass per finding; no separate final record-verification pass.

## Suggested next batch

1. N-30 (stdin for `.cmd` shims), then N-18 and N-19 (file gates).
2. R-2/N-32 (quoted paths) and N-31 (env secrets and output redaction).
3. R-3, R-4, N-33, N-20 (shell names, adb in terminal).
4. N-23 (lockfile), N-21/N-34 (document or secure the LAN remote), N-22.
5. The rest as convenient. Every fix needs a regression test; the system prompt must stay under 6,900 characters.
