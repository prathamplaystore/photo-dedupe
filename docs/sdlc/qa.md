Feature: local-web-ui
Verdict: PASS
Blocking findings: 0 (0 Blocker, 0 Major, 4 Minor notes)
Checks run: ruff check, ruff format --check, node --check app.js, pytest (89 passed), photodedupe --version (2.0.0), ui_launcher --smoke-test, live HTTP API + CLI E2E, Playwright headless Chromium E2E (desktop 1280x800 + mobile 375x812)
Environment: Windows 11, Python 3.12 (.venv), live 127.0.0.1 server + throwaway %TEMP% folders outside repo (verified deleted)
Live data touched: None (zero repo DBs/CSVs or user folders touched)
Next stage: /ship

## Post-fix verification on `3805e03`

After commit `3805e03` (enforcing `size_bytes` check on undo retries, two small `app.js` folder-input/picker guards, version bump to `2.0.0`, `README.md` rewrite, and synthetic screenshot `docs/web-ui-review.png`), ran the full verification suite directly against `HEAD` (`3805e03`) to complement the independent Playwright/live-server QA pass on `1483d12` (the independent QA subagent for `3805e03` hit a 429 quota error, so this delta check was run directly):

- `.venv\Scripts\ruff.exe check .` → `All checks passed!` (exit 0)
- `.venv\Scripts\ruff.exe format --check .` → `35 files already formatted` (exit 0)
- `node --check photodedupe/ui_assets/app.js` → exit 0
- `.venv\Scripts\python.exe -m pytest -q` → `89 passed in 5.16s` (exit 0, includes `test_quarantine.py` undo-retry size-mismatch regression test)
- `.venv\Scripts\photodedupe.exe --version` → `photodedupe 2.0.0` (exit 0)
- `.venv\Scripts\python.exe -m photodedupe.ui_launcher --smoke-test` → `smoke-test OK: HEIC decode + localhost UI verified` (exit 0)
- GitHub Actions CI (`52823295698`): `test (windows-latest)` passed in 54s; `test (macos-latest)` timed out acquiring a hosted macOS arm64 runner due to GitHub runner capacity (no test failure; previous commit `1483d12` passed on both `windows-latest` and `macos-latest`).

## Summary

Fresh independent QA for `/check` verified the running `photodedupe` application end-to-end against `docs/sdlc/scope.md`, `docs/sdlc/design.md`, `docs/sdlc/explain/README.md`, and `docs/sdlc/build-notes.md`, including the latest multi-folder Step 1 UI, crash-safe `'moving'` undo recovery, and manual keeper preservation during bulk similar approvals. All static checks, JS syntax checks, 89 pytest tests, `--smoke-test`, live CLI/HTTP API E2E checks, and full headless Chromium Playwright verification with visual screenshot inspection at 1280×800 and 375×812 passed with zero Blocker or Major findings.

## Checks run

| Check | Command / Target | Result | Details |
|---|---|---|---|
| Lint | `.venv\Scripts\ruff.exe check .` | PASS | `All checks passed!` (exit 0) |
| Format | `.venv\Scripts\ruff.exe format --check .` | PASS | `35 files already formatted` (exit 0) |
| JS syntax | `node --check photodedupe/ui_assets/app.js` | PASS | Exit 0 |
| Test suite | `.venv\Scripts\python.exe -m pytest -q` | PASS | `89 passed in 3.85s` (exit 0) |
| Launcher smoke test | `.venv\Scripts\python.exe -m photodedupe.ui_launcher --smoke-test` | PASS | `smoke-test OK: HEIC decode + localhost UI verified` (exit 0) |
| Live CLI & HTTP API E2E | `photodedupe` CLI pipeline + `ui_server.create_server` on `127.0.0.1:0` against throwaway `%TEMP%` folders | PASS | CLI `scan`→`hash`→`metadata`→`phash`→`report`→`apply --dry-run`, 3-folder scan, exact + portrait WhatsApp near + `.heic` + corrupt/AppleDouble handling, upright EXIF & SVG video thumbnails, auth/Host/CSRF security, disconnected folder state, manual keeper preservation across bulk similar, bulk exact skip preservation, apply + restart persistent `last_batch` + undo, crash-recovery for interrupted `'moving'` rows, Settings instant re-group, and folder-switch pruning all passed (exit 0) |
| Headless browser E2E & visual once-over | Playwright Chromium against live `photodedupe ui --no-browser --port 0` | PASS | Multi-folder Step 1 (empty validation, add up to 4 / remove to 3 folders) → Step 2 scan → Step 3 thumbnails/filters/skip/bulk exact/manual keeper swap + bulk similar double-confirmation modal (`Your 1 hand-picked group stays untouched.`) + Settings drawer → Step 4 Finalize + Move to quarantine + reload persistent Undo banner + Undo + switch to unique folder (empty state); 0 console errors, 0 page errors, 0 external network requests; 10 screenshots visually inspected at 1280×800 and 375×812 (exit 0) |

## Live-server, CLI & browser verification details

Executed against throwaway temp folders outside the repository (`%TEMP%\photodedupe_qa_api_*` and `%TEMP%\photodedupe_qa_browser_*`, all verified deleted after completion):

1. **CLI pipeline regression check:**
   - Executed `photodedupe --help`, `scan`, `hash`, `metadata`, `phash`, `report`, and `apply --exact-only --dry-run` on throwaway files and DB; all exited 0 and generated the expected CSV report.
2. **Multi-folder Step 1 UI & 3-folder cross-location scan:**
   - Verified clicking **Start read-only scan →** with an empty folder displays the plain inline error (`Choose at least one photo folder before starting the scan.`).
   - Added 4 folders with **+ Add another folder or drive**, removed the 4th with **Remove**, and scanned 3 separate folders (`FolderA`, `FolderB`, `FolderC`) containing cross-folder exact JPEG duplicates (`beach.jpg`, `garden.jpg`), byte-identical `.mp4` videos (`clip.mp4`), an EXIF-rotated (`Orientation=6`) portrait original (`Trip/trip.jpg`) + smaller EXIF-stripped WhatsApp copy (`WhatsApp Images/IMG-WA001.jpg`, 60 days later) + tiny `.thumbnails/tiny.jpg`, an iPhone `iPhone/sunset.heic` + smaller `Shared/sunset_small.jpg`, a corrupt JPEG (`Broken/corrupt.jpg`), and a macOS AppleDouble file (`._ghost.jpg`).
   - Verified `._ghost.jpg` was excluded from SQLite `files`, `corrupt.jpg` logged `Truncated File Read` without aborting the scan, and all 5 duplicate groups (3 exact, 2 near) formed accurately with upright EXIF-transposed portrait thumbnails (`height > width`), valid `.heic` JPEG thumbnails, and SVG video placeholders (`naturalWidth > 0` in Chromium).
3. **Manual keeper preservation, bulk safety & Settings re-grouping:**
   - Skipped one exact group and ran bulk exact approval: only the 2 non-skipped exact groups were approved while the skipped group stayed untouched.
   - Manually swapped the keeper on one near-duplicate group (`Keep this instead`, `strategy="manual"`), then triggered **Keep all originals · Recommended**. The double-confirmation modal opened with side-by-side kept/quarantined counts and the plain note `Your 1 hand-picked group stays untouched.`; confirming preserved the manual keeper (`strategy="manual"`) while approving the remaining near-duplicate group.
   - Confirmed `POST /api/groups/bulk` for similar groups without `confirmed: true` returns `400`.
   - Toggled `near_matching_enabled` via `POST /api/settings` and confirmed instant re-grouping (5 → 3 → 5 groups) without re-scanning.
4. **Quarantine, persistent Undo, crash-recovery & folder-switch pruning:**
   - Verified Step 4 renders no redundant radio controls, moves only approved extras into `<root>/_duplicates_review/`, preserves at least one copy in every group and both copies of skipped groups, and writes `applied_log.csv`.
   - Restarting the server against the same DB and reloading Chromium hydrated the persistent **Last quarantine batch** banner (`last_batch` with `undone_at: null`), and clicking **Undo last move** restored every file to its original path (`conflicts=0`, `errors=0`, `fully_undone=True`).
   - Simulated a crash-interrupted `'moving'` row in `quarantine_moves` where the file was already moved into `_duplicates_review/`: `GET /api/state` surfaced it in `last_batch` (`file_count=1`) and `POST /api/quarantine/undo` restored the file cleanly to its original path (`restored=1`, `fully_undone=True`).
   - Switching Step 1 to a new folder pruned all prior `scan_roots`, files, and groups completely; scanning a folder with a single unique photo rendered the empty state (`No duplicates found in these folders. Your photos were never changed.`).
5. **Security, offline & voice checks:**
   - Unauthenticated `GET /api/state`, unauthenticated `POST /api/settings`, bad `Host` header, and cookie-only `POST` without `X-Session-Token` all returned `403`. `GET /?token=...` set an `HttpOnly; SameSite=Strict` cookie and stripped `?token=` from the browser URL bar.
   - Disconnected/nonexistent folder path returned `state: "disconnected"` with calm plain-English recovery guidance (`Couldn't reach ...`).
   - Zero external network requests, zero console errors, zero page errors; main 4-step wizard contained zero banned jargon (`SHA-256`, `pHash`, `Hamming`, `SQLite`, `EXIF`) and displayed `Near-duplicate matching covers photos; videos are matched byte-for-byte.`.

## Visual once-over (Playwright screenshots)

Inspected all 10 captured full-page screenshots in `docs/sdlc/screens/`:
- Desktop (`1280×800`): `step1-desktop.png`, `step3-desktop.png`, `step3-modal-desktop.png`, `settings-drawer-desktop.png`, `step4-plan-desktop.png`, `step4-done-desktop.png` — Look B (Crisp Studio Lightbox) renders cleanly with crisp contrast, dark photo mats, clear visual hierarchy (`btn-soft-primary` on `Approve & next →` vs cobalt `Finalize →`), and no clipping or overlapping text.
- Mobile (`375×812`): `step1-mobile.png`, `step3-mobile.png`, `step4-plan-mobile.png`, `step4-banner-mobile.png` — usable overall with two narrow-viewport overflow items noted as Minor below.

## Findings

No Blocker or Major findings.

- **Minor — Narrow mobile (375px) table clipping on Step 4 (`docs/sdlc/screens/step4-plan-mobile.png`):** The 4th column (`SPACE`) of `.plan-table` clips at the right edge at 375px width. Non-blocking for a desktop Mac/Windows utility (total space is also shown directly above in the stat card).
- **Minor — Narrow mobile (375px) long-path overflow in Undo banner (`docs/sdlc/screens/step4-banner-mobile.png`):** Unbroken Windows paths in `#last-batch-sub` slightly overflow the right edge of `#last-batch-banner` at 375px width (needs `overflow-wrap: anywhere` matching `#plan-dest-path`). Non-blocking.
- **Minor — Folder 2 header button wrapping on Step 1 (`docs/sdlc/screens/step1-desktop.png`):** On `FOLDER 2 · BACKUP OR EXTERNAL DRIVE`, the longer label causes `Remove` and `Choose folder…` to stack onto two lines while Folders 1 and 3 stay on one line. Cosmetic only; non-blocking.
- **Minor — Singular verb grammar in bulk exact banner (`photodedupe/ui_assets/app.js`):** When `exactCount === 1`, the bulk exact row reads `1 exact group are byte-for-byte identical.` (`are` instead of `is`). Cosmetic only; non-blocking.
