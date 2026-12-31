Feature: local-web-ui
Status: Built (Slices 1–5 complete, pushed to origin/t3/photo-dedupe-ux-overview)
Summary: 100% offline local web UI (Look B), reversible quarantine + undo, MIH WhatsApp matching, Settings drawer, CI & PyInstaller bundle
Verified: ruff check (pass), ruff format --check (pass), node --check app.js (pass), pytest (89 passed), --smoke-test HEIC+API (pass)
Commits: 504a712 (slice 1), b1d39d5 (slice 2), 41ecf7c (slice 3), 3481f04 (slice 4), beb1f31 (slice 5), 6e81e18 (check fixes + demo tweaks), 1483d12 (multi-folder + moving undo + manual keepers), 3805e03 (undo retry guard + v2.0.0 + README/screenshot)
Not run locally: PyInstaller macOS/Windows frozen archive build (configured in .github/workflows/release.yml for /ship)
Next stage: /ship

## What changed

- **Slice 1 (`504a712`) — Cross-OS engine hardening & MIH matching:** Upgraded SQLite to schema v2 (`db.py`) with `PRAGMA busy_timeout`, v1→v2 migration, `exif_checked`, `app_settings`, `scan_roots`, `group_decisions` (keyed by `group_key`), and quarantine tables. Fixed macOS `._*` AppleDouble / junction / `_duplicates_review` skipping (`inventory.py`), removed `|` delimiter fragility (`hashphase.py`), separated corrupt images from drive disconnects (`exif_extract.py`, `metadataphase.py`), added `ImageOps.exif_transpose` + deduplicated 4×16-bit MIH + star verification (`phashphase.py`), and added plain-English keeper reasons + safe `keep_smaller` mode + single-transaction `report` rebuild (`reportphase.py`).
- **Slice 2 (`b1d39d5`) — Reversible quarantine, undo & `apply` CLI:** Added `quarantine.py` with same-drive `_duplicates_review/` placement, `samefile`/size/mtime pre-checks, no-overwrite moves (`os.link`+`unlink` / `O_CREAT|O_EXCL` fallback), immediate SQLite + `applied_log.csv` recording, conflict-safe `undo_batch()`, and real `photodedupe apply` (`--exact-only`, `--report`, `--undo`, `--dry-run`) in `cli.py`.
- **Slice 3 (`41ecf7c`) — Interruptible runner, thumbnails & secured local API:** Added `runner.py` (single-writer background orchestrator with pause/resume/cancel and drive-disconnect detection), `thumbs.py` (EXIF-transposed `.heic`/`.jpg` thumbnailer with 200 MB / 2,000-file bounded cache), and `ui_server.py` (stdlib `ThreadingHTTPServer` bound strictly to `127.0.0.1` with `Host` + session cookie/token enforcement on all `/api/*` routes and subprocess native folder picker).
- **Slice 4 (`3481f04`) — Look B Local Web UI & Settings drawer:** Built offline `photodedupe/ui_assets/{index.html,styles.css,app.js}` implementing Look B (Crisp Studio Lightbox), 4-step Guided Wizard + Focus Card review, exact bulk approve + 2-button Smaller & Similar (`Keep all originals` / `Keep all smaller / compressed copies`) with live side-by-side double-confirmation modal, and tucked-away 3-knob `Settings` drawer with instant re-grouping. Configured `package-data` in `pyproject.toml`.
- **Slice 5 (`beb1f31`) — Desktop launcher, PyInstaller spec, CI & docs:** Added `ui_launcher.py` (`--windowed` `None` stdio guard, `--pick-folder`, `--smoke-test`), `packaging/photodedupe.spec` (collecting `pillow_heif` native libraries and `ui_assets`), `.github/workflows/ci.yml` (`windows-latest` + `macos-latest`), `.github/workflows/release.yml`, and updated `README.md` with `photodedupe ui`, `apply`/`--undo`, and the 2-step unsigned first-open guide.

- **Check-fix pass & demo UI polish:** Resolved all 8 blocking `/check` findings (unified overlapping exact+near rows so every file appears in strictly one row, pruned unselected roots on fresh UI scans, paginated Review UI past 200 groups, hydrated persistent Undo banner from `last_batch` + honest `moved == 0` rendering, verified both keeper & removals against reviewed `members_json` snapshot + blocked apply/undo while paused, respected skipped exact groups & manual keepers, re-checked pHash distance on keeper swaps, logged move intent before moving and fell back cleanly if `applied_log.csv` is locked) plus the 3 live-demo UI tweaks (`btn-soft-primary` on `Approve & next →`, renamed `Review quarantine plan →` to `Finalize →`, removed redundant Step 4 confirmation radio cards).

- **Final polish pass:** Added multi-folder Step 1 UI (`+ Add another folder or drive`, supporting 1–10 folders/drives), crash-recovery for interrupted `'moving'` rows in `undo_batch()` + `/api/state` `last_batch`, and preserved hand-picked `strategy='manual'` keepers during bulk similar approvals (with a plain modal note).

## How it was verified

- `.venv\Scripts\ruff.exe check .` → `All checks passed!`
- `.venv\Scripts\ruff.exe format --check .` → `35 files already formatted`
- `node --check photodedupe/ui_assets/app.js` → `JS syntax OK`
- `.venv\Scripts\python.exe -m pytest -q` → `89 passed` (including HEIC decode, portrait WhatsApp 90-day-apart near-matching, `samefile`/no-overwrite quarantine guards, localhost `Host`+token security, Settings instant re-group, voice/offline checks, and `--smoke-test`).

## Notes & items deferred

- Local PyInstaller binary build wasn't run on this machine (PyInstaller is not installed in `.venv` dev deps); `ui_launcher.py --smoke-test` passed in Python and the frozen build + frozen `.heic` smoke test run automatically in `.github/workflows/release.yml` during `/ship`.
- Note: `docs/sdlc/explain/plan-erd.md` suggested explicit `FOREIGN KEY` and secondary indexes (`idx_report_group_key`, `idx_quarantine_moves_batch_id`), and `plan-components.md` suggested serializing Settings behind `write_lock` + bounding the thumbnail cache — all of these were folded into Slices 2 and 3.
