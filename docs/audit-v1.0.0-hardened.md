# Audit: v1.0.0-hardened

> **Status after the fixes (2026-12-24): all blocking items are resolved.**
>
> - A-01, A-02, A-03, A-04, A-05 and A-14 were resolved on `0d2848e`. The merge also closed A-08, A-09 and A-18.
> - The tag `v1.0.0-hardened` now points to `0d2848e`, and CI passed on it (run 51470290271). The local full suite gave 2993 passed, 2 skipped.
> - The other post-release items in section 5 are still open. No real model, Telegram or voice session has been tested.
>
> The rest of this report, including the NO-GO verdict and the line numbers, describes the code before these fixes (`main` at `a3c49eb`, tag at `025aa70`).

Date: 2026-12-24. Read-only audit: no source, test or git changes were made in the repository. This report is the only new file.

## 1. Executive summary

**Verdict: NO-GO for `v1.0.0-hardened` as it stands.**

No commit contains the whole release. The tag has the security hardening but not the new routing and file checks. `main` has the routing and file checks but not the security hardening. Merging them gives no text conflicts, but two tests fail.

Six items block the release. The largest is the merge; the other five are small code fixes. Two of those five (A-02 and A-03) were tried on a scratch copy of the merge and work.

| Tree | Commit | Full test suite | Lint (CI rules) | CI on GitHub |
|---|---|---|---|---|
| `main` | `a3c49eb` | 2557 passed, 5 skipped | pass | never run (3 commits not pushed) |
| Tag `v1.0.0-hardened` | `025aa70` | not run in this audit | not run | passed |
| Security branch `fix/follow-up-batch-context` | `2dfc865` | not run in this audit | not run | passed (PR #1 is open) |
| Trial merge of `main` and the security branch | scratch copy | **2 failed**, 2957 passed, 5 skipped | pass | none |

**What becomes a GO:** the six blocking items in section 5 are done, the full suite and CI are green on the merge commit, and the tag points to that commit.

### How the audit was run

| Role | Access | Notes |
|---|---|---|
| Code Auditor | Code, tests, git history (read-only) | Claims marked RUN were reproduced with a scripted fake model, no network and a temporary data folder. READ means code reading only. |
| Finding-Only Reviewer | Auditor's findings table and claims only | A separate agent that made 0 file, search or shell calls. It could also see the original request, which names some edge cases. |
| Arbiter | Both outputs, plus new test runs to settle disputes | The auditor and the arbiter were the same agent, so the arbiter is not fully independent. Disputes were settled by running code where possible. |

`git status` is clean. There are no uncommitted changes and no stashes, so there was no working-tree diff to review.

## 2. Code Auditor findings

Severities are the final ones after arbitration. Line numbers refer to `main` at `a3c49eb`. "Merge" means the trial merge.

### Blocking

| ID | Severity | File:Line | Root cause | Minimal fix | Affects | Evidence |
|---|---|---|---|---|---|---|
| A-01 | Critical | git refs | The tag and `main` split at `2c0eeba`. `main` lacks 4 security-branch commits (`021dd8b`, `b2d88d6`, `025aa70`, `2dfc865`). The tag lacks `2dfc865` and `main`'s 3 commits (`57703f1`, `2f2a698`, `a3c49eb`). The tag is not on the remote. | Merge the security branch into `main`, rerun the checks, then move the tag to the merge commit. | all | RUN |
| A-02 | Medium | `src/services/model_router.py:163` | The security branch's spending cap raises `BudgetError` (a `RuntimeError`). The router only catches `OSError`, so the local backup is never tried over budget. `.env.example:64-65` promises it is. This also causes the 2 failing tests. | Catch `(OSError, usage_tracker.BudgetError)`. Update the 2 tests and `CLAUDE.md:152`, which still allow a cheaper paid model over budget. | merge only | RUN, fix tried |
| A-03 | High | `src/agent/tools/files.py:376`, `src/agent/verifiers.py:48` | Renaming a folder works on disk but is reported as failed. The code asks "is the destination a folder?" after the move, when the renamed folder itself answers yes, so it looks for `New/Old`. | Work out the final path before the move, return it, and have the verifier check exactly that path. Allow for case-only renames. | tag, main, merge | RUN, fix tried |
| A-04 | High | `main.py:289`, `src/agent/memory.py:25-39` | With Ollama active and an Anthropic key saved, the background summarizer still sends old conversation text to `api.anthropic.com`. `.env.example:64` says this never happens. | Summarize only when the active provider is Anthropic, and drop the waiting messages otherwise. | tag, main, merge | RUN (request captured before sending) |
| A-05 | High | `src/agent/executor.py:1673`, `2008-2031` | A turn that reaches the step limit replies "Successfully completed the requested action!" with `success=True`. | Say that the step limit was reached and return `success=False`. | tag, main, merge | RUN |
| A-14 | High | `src/agent/tools/files.py:361-368`, `375` | Moving a file onto an existing file replaces it for good (not through the Recycle Bin). The approval text says only "Move/rename: a -> b". | Add "(replaces the existing file)" to the approval text when the target exists. | tag, main, merge | RUN |

### Closed by the merge (rerun to confirm)

| ID | Severity | File:Line | Root cause | Affects | Evidence |
|---|---|---|---|---|---|
| A-08 | High on `main` | `src/agent/executor.py:651`, `663-667` | When the model leaks raw window code as text, `main` moves a window without the approval required after untrusted content. It also reports success when the move failed. | main only | RUN |
| A-09 | Medium | `src/services/usage_tracker.py:83-85`, `135-144` | One failed read of the usage file (for example a lock) makes the next save replace the whole history. | main only | RUN |
| A-18 | Low | `src/services/usage_tracker.py:21` | Old prices: `main` overstates Haiku 5.5 by 10 times and Sonnet 5.5 by 1.5 times. The security branch's table matches Anthropic's pricing page (checked 2026-12-24). | main only | Checked online |

### Post-release

| ID | Severity | File:Line | Root cause | Minimal fix | Affects | Evidence |
|---|---|---|---|---|---|---|
| A-06 | Medium | `src/agent/executor.py:1066-1070`, `src/agent/verifiers.py:124-132` | A verifier returns `None` for "passed", "could not check" and "crashed". All three are stored as `verified: true`, which the model reads. | Set `verified` only when a check really ran. | tag, main, merge | RUN |
| A-07 | Medium | `src/agent/memory.py:122-137`, `145-150` | "Forget everything" while a summary is being written: the old summary comes back afterwards. It stays in RAM until restart and is not saved to disk. On `main`, recent email subjects also survive (`executor.py:2114-2126`); the merge fixes that part. | Ignore a summary that started before the last clear. | tag, main, merge | RUN |
| A-10 | Medium | `src/agent/executor.py:1491`, `1665`, `src/services/model_router.py:164-169` | After a fallback, the per-turn record names the planned model, but its cost comes from the model that answered. Nothing marks the fallback. If every model fails, the record shows the planned model at cost 0. Daily totals are correct. | Record the model that answered and a `fallback` flag. | main, merge | RUN |
| A-19 | Medium | `src/services/ai_client.py:236`, `333`, `src/services/model_router.py:159` | A provider that hangs is tried 3 times at 120 s each, so the backup starts after about 363 s, on every request. | Use one attempt when a fallback exists. | main, merge | RUN (simulated time) |
| A-11 | Low | `src/agent/executor.py:1582-1584`, `src/agent/complexity.py:42-43` | `history_depth` is never passed, so the `deep_history` rule cannot fire. See section 3. | Remove the rule and the parameter. | main, merge | RUN |
| A-12 | Low | `src/agent/executor.py:1587-1590`, `src/services/model_router.py:125-138` | A tainted resume calls the router a second time. With auto-routing on, the next 2 chat turns also use the primary model. | Do not count a resume in the router's streak. | main, merge | RUN |
| A-13 | Low | `src/agent/executor.py:68-76`, `src/agent/tool_router.py:31,34`, `src/agent/complexity.py:32-41` | Everyday sentences are rated L3: a comma or "and" counts as compound, "search" counts as research, and "youtube" is in two packs. | Tighten the three rules before auto-routing is turned on by default. | tag, main, merge | RUN |
| A-15 | Low | `src/agent/tools/files.py:98-100` | A folder listing stops at 200 entries and reports `count: 200` without saying it was cut. | Report the real total and a `truncated` flag. | tag, main, merge | RUN |
| A-16 | Low | `src/agent/executor.py:1267-1269`, `src/services/usage_tracker.py:26,128` | Tokens used by a tool in the parallel pool are missing from the per-turn record. Daily totals include them. | Pass the turn ID to the pool threads. | tag, main, merge | RUN |
| A-17 | Low | `src/agent/executor.py:1060-1064` | If the automatic retry of a read-only tool crashes, the whole turn ends. Only the first attempt is guarded. | Guard both attempts. | tag, main, merge | RUN |
| A-20 | Low | `CLAUDE.md:117`, `CLAUDE.md:160`, `.env.example` | `CLAUDE.md` says typing and hotkeys run directly, but the code makes them conditional. The stated test count (2482) is old. `.env.example` lacks `AI_FAST_MODEL`, `MAX_AGENT_STEPS`, `OLLAMA_TIMEOUT` and `TELEGRAM_OWNER_USER_ID`. | Update the docs. | main, merge (tag's docs not checked) | READ |
| A-21 | Low | `src/agent/executor.py:538`, `675`, `863` | Old cleanup code deletes four exact file names (`inspect_wa.ps1`, `inspect_ocr.ps1` and their `_out.json` files) from the current folder. | Delete the cleanup code. | tag, main, merge | RUN |
| A-22 | Low | `src/services/model_router.py:140-156` | During an outage, a tainted resume can move from Sonnet to Haiku. `complexity.py:27` says such work is "never downgraded". The approval gate still holds. Needs auto-routing on. | Pass the taint to the fallback choice, or correct the comment. | main, merge | RUN |
| A-23 | Low | `src/services/model_router.py:62-68` | When the user switches from a local provider to a cloud one, the current chat window goes to the cloud with the next message. `.env.example:64` says a local chat is never sent. | Clear the chat on that switch, or correct the sentence. | tag, main, merge | RUN |
| A-24 | Low | `src/agent/executor.py:1580-1592` | A resumed turn records the `compound` flag of whichever turn ran last. Only the statistics are wrong. | Save and restore the flag with the paused turn. | tag, main, merge | RUN |

### Files with no separate finding

- `src/agent/working_state.py`: only the "forget everything" gap in A-07. The security branch rewrites much of this file, and that new code was not audited line by line.
- `src/agent/tool_router.py`: only the "youtube" overlap in A-13.
- `file_write` checks: content is compared byte for byte with up to 4 reads. A file that cannot be read back is reported as failed on `main`; the tag reports it as verified.

## 3. The four edge cases named in the request

| Edge case | Result |
|---|---|
| **`history_depth` wiring** | Not wired. After 15 turns (30 messages) the executor had passed only `active_packs`, `compound` and `local_intent_hit`. The title of `57703f1` ("wire ... deep_history classifier") is wrong. Wiring it would not help: the stored window is capped at 20 messages, so that count never passes the limit, and a count for the whole session would keep every later turn on the primary model (10 of 10 in a simulation). Commit `6b13dac` had already removed a similar rule. |
| **Tainted-resume side effects** | The taint and the approval gate survive the resume. With auto-routing off, the model stays the same and only the recorded level becomes L3. With it on, the primary model is used and the next 2 chat turns stay on it (A-12). A pinned model is respected. An outage can still move the turn to the cheaper model (A-22). |
| **Usage records after a fallback** | The per-turn record names the wrong model (A-10). This happens both between Claude models and with a named backup provider. Daily totals name the right model. |
| **Folder-rename regression** | Confirmed, but it is not new. The check dates from `1f6c3be` (2026-11-23) and `1547c0b` (2026-11-30), so 1.0.0 already had it. It affects plain renames, case-only renames and a simulated move to another drive. Moving a folder into an existing folder is fine. After a PIN approval the model is told `file_move failed`. No test covers a folder rename. |

## 4. Blind-review challenges and unresolved gaps

### How each challenge was settled

| ID | Challenge | Ruling |
|---|---|---|
| B-01 | The tag's missing security commit was not named. | Accepted. It is `2dfc865`; A-01 now lists every commit. |
| B-02 | Most findings did not say which tree they affect. | Accepted. The checks were rerun on all three trees and an "Affects" column was added. |
| B-03 | No test result for the merged tree. | Accepted. It was run: 2 tests fail. |
| B-04 | "Over budget" is undefined on `main`. | Clarified. On `main` the budget only shows a warning and limits fallbacks. On the security branch it refuses paid calls. |
| B-05 | A-02 is rated too high. | Accepted: High to Medium. It still blocks, because the merge cannot pass its tests without it. |
| B-06 | The proposed A-03 verifier fix could hide a failed move. | Accepted. The fix now checks one exact path. |
| B-07 | "Regression" is unproven and rename variants are missing. | Accepted. See section 3. |
| B-08 | The A-04 fix misses a chat that switches provider. | Accepted. The fix now drops waiting messages, and A-23 was added. |
| B-09 | "Sends to Anthropic" was only inferred. | Rejected. The final address and message text were captured just before sending. |
| B-10, B-11 | The A-10 fix would still hide a fallback, and failure cases are missing. | Accepted. Mixed-model and all-failed turns were run, and a flag was added to the fix. |
| B-12 | A-11 is dead code, so Medium is too high. | Accepted: Medium to Low. |
| B-13 | Tainted resumes were tested only for routing. | Partly settled. The gate holds and A-22 was found. Denied and cancelled approvals were not run. |
| B-14 | The comma fix does not cover all A-13 samples, and six samples give no rate. | Accepted. The fix now covers three rules, and severity drops to Low while auto-routing is off. |
| B-15 | A-06 contradicts the byte-for-byte claim for `file_write`. | Partly accepted. An unreadable file is reported as failed. Only a crash inside the verifier is stored as verified. |
| B-16 | A-14, A-08 and A-21 are rated too low. | A-14 raised to High and blocking. A-08 raised to High on `main`. A-21 stays Low because it matches only four exact names. |
| B-17 | A-07 is two defects, and might reach the disk. | Accepted as two parts. The summary is never saved to disk, so it does not block. |
| B-18 | The new prices could be wrong. | Settled. They match Anthropic's page. |
| B-19 | A-19 is too low and was not run. | Accepted: Low to Medium. The wait is about 363 s. |
| B-20 | A-05 mixes a user cancel with the step limit. | Accepted. The app cancels a turn only at shutdown, so that part is minor. No caller in `main.py` or `ui_server.py` reads `success`, so the harm is the false text. |
| B-21 | Several fixes are scope creep for a hardening release. | Accepted. They are post-release. |
| B-22 | No statement on working state. | Accepted. Added under section 2. |

### Still open

- **Real use was not tested:** no real model, Telegram, voice or HUD session was run. What the real model does after a false "move failed" is unknown; it might try the move again.
- **The security branch was not reviewed in full.** It was checked for these findings and through the test suite only.
- **A real second drive was not used.** The cross-drive rename was simulated.
- **A-04, A-05 and A-14 fixes are untested proposals.** Only the A-02 and A-03 fixes were tried.
- **Denied and cancelled approvals on tainted resumes** were not run.

## 5. Action queue

### Blocking, in this order

1. **A-01, part 1:** merge `fix/follow-up-batch-context` into `main` on a new branch. This also closes A-08, A-09 and A-18.
2. **A-02:** let the router use the local backup when the cap refuses a call, and update the 2 failing tests and `CLAUDE.md:152`.
3. **A-03:** fix the folder-rename check in both files. Add tests for a rename, a case-only rename and a move into an existing folder.
4. **A-14:** mention the overwrite in the move approval text. Add one test.
5. **A-04:** stop the summarizer when the provider is not Anthropic. Add one test.
6. **A-05:** report the step limit honestly. Add one test.
7. **A-01, part 2:** push, wait for green CI, then move the tag. The current tag was never pushed, so moving it affects nobody else.

### Post-release, by priority

1. A-07 (forget everything) and A-06 (`verified` flag).
2. A-10 (fallback records) and A-19 (slow fallback).
3. A-13, A-12, A-22 and A-11, before auto-routing is turned on by default.
4. A-23 and A-20 (docs and the local-chat promise).
5. A-15, A-16, A-17, A-21 and A-24.

### Commands to re-verify

Run from the project root, on the merged branch. They work in PowerShell and Git Bash.

```text
# 1. Lint, same rules as CI
ruff check --isolated --no-cache --select E9,F63,F7,F82 .

# 2. The two tests that fail after the merge (A-02)
python -W error -m pytest -p no:cacheprovider -q tests/test_providers.py -k over_budget

# 3. Routing, classifier, fallback, verifiers, moves and summary
python -W error -m pytest -p no:cacheprovider -q tests/test_complexity.py tests/test_auto_model_routing.py tests/test_providers.py tests/test_local_router_verifiers.py tests/test_post_action_verification.py tests/test_conditional_moves.py tests/test_rolling_summary.py tests/test_working_state_and_ux.py tests/test_compound_tasks.py tests/test_usage_tracker_turns.py

# 4. Security hardening from the other branch
python -W error -m pytest -p no:cacheprovider -q tests/test_audit4_hardening.py tests/test_audit4_closeout.py tests/test_env_secret_exposure.py tests/test_gate_integrity.py tests/test_approval_pin.py

# 5. Full suite, same as CI
python -W error -m pytest -p no:cacheprovider -q

# 6. Both lines are in the release: each command must print nothing
git log --oneline HEAD..fix/follow-up-batch-context
git log --oneline v1.0.0-hardened..HEAD
```

The last command prints nothing only after the tag has been moved.
