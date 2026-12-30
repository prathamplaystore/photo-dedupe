Feature: local-web-ui
Approach: Stdlib ThreadingHTTPServer + Look B vanilla web UI + Settings drawer + reversible quarantine/undo + MIH near-matching
Appetite: A few days (5 vertical slices; release publishing kept in Go live)
One-way doors: 3 (SQLite schema v2 + portrait re-hash, per-drive quarantine layout, unsigned browser-launched bundles)
External deps added: Zero (reuses existing Python stdlib + Pillow + pillow-heif + imagehash)
Tests: Unit + API + cross-OS CI (macos-latest, windows-latest) + frozen .heic smoke test
Next stage: /build

## Architecture choices

### 1. Local HTTP server framework
1. **Python stdlib `http.server.ThreadingHTTPServer` + vanilla HTML/CSS/JS** *(Picked)* — Zero new runtime dependencies, zero extra PyInstaller hooks or compiled extensions, instant startup, trivial to test in pytest on an ephemeral `127.0.0.1:0` port, and 100% offline.
2. **Flask** — Cleaner routing syntax, but adds ~7 pure-Python packages for ~12 simple JSON/file endpoints.
3. **FastAPI + Uvicorn** — Adds Rust `pydantic-core` and ASGI packaging complexity to PyInstaller for a single-user localhost utility.

### 2. Desktop launch shell & folder picker
1. **Auto-open default browser (`webbrowser.open`) + native OS folder dialog run in a short-lived subprocess (`--pick-folder` using `tkinter.filedialog` on Windows, `osascript` on macOS, manual path input fallback)** *(Picked)* — Reuses the browser already on every Mac and Windows machine, avoids WebView2/PyObjC packaging bugs, keeps Tk/Cocoa strictly on a subprocess main thread (never inside an HTTP worker thread), works identically for double-click downloads and CLI `photodedupe ui`, and returns real absolute filesystem paths (which browser `<input webkitdirectory>` withholds).
2. **`pywebview` native window** — Adds platform WebView2/WebKit/PyObjC packaging fragility that blows a few-days appetite.
3. **Browser `<input webkitdirectory>` only** — Browsers hide real paths on disk, making read-only 100k-file SQLite scans and moving files to `_duplicates_review/` impossible.

### 3. Catching different-size WhatsApp near-duplicates (`phashphase.py`)
1. **4×16-bit Multi-Index Hashing (MIH) over 64-bit `files.phash` with unique-hash deduplication, star verification, and EXIF-transposed hashing, configurable via Settings (`Strict = 4`, `Balanced = 7` default, `Loose = 10`)** *(Picked)* — Today `phashphase.find_near_duplicates` (`photodedupe/phashphase.py:183-205`) only compares images within a 24h capture-time window OR ±20% file size, missing a 4 MB original vs. a 180 KB WhatsApp copy saved days later (stripped EXIF, 2,122% size difference). Deduplicating identical 64-bit hashes first avoids O(k²) blowups on blank/identical hashes; 4×16-bit MIH (1-bit neighbors for `d <= 7`, ~1.0s on 50k images; 2-bit neighbors for `d <= 10`, ~6.7s on 50k images) catches 100% of matching pairs regardless of size or date; star verification (requiring every removed member to be within `max_distance` directly of the chosen keeper) prevents Union-Find chaining of unrelated dark/flat images; applying `ImageOps.exif_transpose` during `compute_phash` ensures portrait originals match WhatsApp copies whose rotation was baked into pixels.
2. **Widen `SIZE_RATIO` / `TIME_WINDOW_SECONDS`** — Widening size ratio to 25× collapses into near-all-pairs O(n²) and still hits `MAX_BUCKET_NEIGHBORS = 300` (`phashphase.py:42`).
3. **Exact all-pairs O(n²) comparison** — 50,000 images = 1.25 billion pairs; too slow for large libraries.

## Approach

### Components & data flow

1. **Engine hardening (`inventory.py`, `hashphase.py`, `exif_extract.py`, `metadataphase.py`, `phashphase.py`, `reportphase.py`):**
   - `inventory.py:82-112`: skip symlinks AND Windows junctions (`os.path.isjunction`), skip macOS `._*` AppleDouble files, skip system/quarantine dirs (`.Spotlight-V100`, `.Trashes`, `.fseventsd`, `$RECYCLE.BIN`, `System Volume Information`, `@eaDir`, `.AppleDouble`, `_duplicates_review`), canonicalize paths with `os.path.realpath` / `os.path.abspath`, and prune missing rows under a scanned root **only** when `root.exists()` AND `dir_errors == 0` for that root.
   - `hashphase.py:167-218`: replace `GROUP_CONCAT(path, '|')` / `.split('|')` with plain SQL row iteration grouped in Python so macOS filenames containing `|` never corrupt paths.
   - `exif_extract.py:51-111` + `metadataphase.py:73-116`: distinguish missing/unmounted files (`FileNotFoundError` / `PermissionError` / device-not-ready `OSError`, explicitly NOT `PIL.UnidentifiedImageError` which subclasses `OSError`!) from valid/corrupt images. Track `exif_checked INTEGER DEFAULT 0` on `files` so `metadataphase` retries unchecked files even if `phash` ran earlier, and never marks files on a disconnected drive as checked.
   - `phashphase.py:54-56,143-239`: apply `ImageOps.exif_transpose(img)` in `compute_phash`; replace time/size bucketing with deduplicated 4×16-bit MIH (`find_near_duplicates(conn, *, max_distance=7)`) + star verification so every removed member is directly within `max_distance` of the group keeper (no chained unrelated photos).
   - `reportphase.py:79-216`: retain full per-member attributes (`id`, `path`, `drive_label`, `size_bytes`, `mtime`, `ext`, `exif_datetime`, `exif_camera`, `exif_gps`) to emit plain-English keeper reasons (*"Has camera date"*, *"Larger file"*, *"Named folder"*, *"Not in WhatsApp folder"*, *"Earlier date"*). Support `strategy="keep_original"` (existing priority order) and `strategy="keep_smaller"` (still deprioritizes `.thumbnails`/`Cache` junk and tiny thumbnail files `< 30 KB` so a cache thumb never beats a real photo, then puts `+size_bytes` first on `near` groups). Rebuild `report` inside a single `DELETE` + `INSERT` transaction (no `DROP TABLE` DDL window for concurrent readers). Read `app_settings` defaults when CLI `report` runs without explicit flags so CLI and UI don't silently clobber each other.

2. **Reversible quarantine & undo (`quarantine.py` + `cli.py` `apply`):**
   - Always moves approved extras into `<source_root>/_duplicates_review/<relative_path>` on the same drive/root they came from (derived from `scan_roots`, or for legacy v1 DBs from `os.path.commonpath` per `drive_label` / drive anchor). Keeps moves same-volume (instant, atomic) with a verify-size-then-unlink fallback only on `errno.EXDEV`.
   - **Pre-move safety checks (every single file):**
     1. Confirm at least one group member (the keeper) exists on disk, is NOT in the move list, and `not os.path.samefile(src, keep_path)` (blocks overlapping-root / case-variant / junction self-moves!).
     2. Confirm `src` still matches its recorded `size_bytes` and `mtime` (within 2s tolerance) so files modified after scanning are skipped with a clear warning.
     3. **Never overwrite destinations:** never call `os.replace` or overwriting POSIX `os.rename`; pick a non-existent collision-safe destination (` (1)`, ` (2)`) and move without overwriting (using `os.link` + `os.unlink` where supported, or `shutil.copy2` into an `O_CREAT | O_EXCL`-checked path on filesystems without hard links like exFAT/FAT32).
   - Every single move is committed immediately to SQLite (`quarantine_batches` + `quarantine_moves`) AND appended/flushed to `<source_root>/_duplicates_review/applied_log.csv` so a mid-run crash never loses undo history.
   - `undo(conn, batch_id)` moves files back to `original_path` using the same no-overwrite guard; if a different file now exists at `original_path`, skips it cleanly and reports it instead of clobbering.
   - **CLI `apply` approval contract:** `photodedupe apply` never silently moves unreviewed `near` groups. It accepts: (a) default (`--db`): moves only groups marked `approved` in `group_decisions`, (b) `--exact-only`: explicitly moves byte-identical exact duplicates only, (c) `--report FILE.csv`: moves approved rows from a hand-reviewed CSV (per `dedupe_spec.md` Phase 7), or (d) `--undo [BATCH_ID]`.

3. **Interruptible job runner (`runner.py`):**
   - All four phases (`inventory.py:114`, `hashphase.py:122`, `metadataphase.py:119`, `phashphase.py:77`) accept optional keyword-only `on_progress=None, cancel_event=None, pause_event=None` (default `None` so existing CLI callers stay unchanged).
   - Keep `_parallel` simple: shrink `CHUNK` from `2000` to `64` (instead of rewriting all three thread pools) and check `cancel_event`/`pause_event` between chunks, flushing committed batches before returning and skipping premature `status='hashed'` promotion on cancel (`hashphase.py:155-159`).
   - Drive-liveness check: before starting and on consecutive `FileNotFoundError`/device-disconnect errors, check `root.exists()`. If a drive disconnects, pause cleanly and emit the exact calm error: `"Couldn't reach <path> because the drive was disconnected. Plug it back in and click Resume — your progress is saved."`

4. **SQLite schema v2 & threading (`db.py`):**
   - Bump `SCHEMA_VERSION = 2` (`db.py:39`) with explicit migration when `user_version < 2`:
     - Inspect `PRAGMA table_info(files)`: add `exif_checked INTEGER DEFAULT 0` (backfill `1` where `status IN ('exif_done', 'phash_done')` and any exif/duration is set or file was processed); clear old v1 `phash` values (`UPDATE files SET phash = NULL WHERE phash IS NOT NULL` + reset `status = 'exif_done'` where `status = 'phash_done'`) so portrait photos get EXIF-transposed pHashes cleanly on next run.
     - Recreate derived `report` table once during v1→v2 migration to add `group_key TEXT`, `keeper_reasons_json TEXT`, `members_json TEXT` (avoiding `CREATE TABLE IF NOT EXISTS` silently skipping new columns on existing v1 DBs).
     - Add tables:
       - `scan_roots (drive_label TEXT PRIMARY KEY, root_path TEXT NOT NULL, updated_at REAL)`
       - `app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)` (`similarity_distance`: `4|7|10`, `workers`: `4|8|16`, `near_matching_enabled`: `true|false`)
       - `group_decisions (group_key TEXT PRIMARY KEY, status TEXT NOT NULL, keep_path TEXT, strategy TEXT, updated_at REAL)` — keyed on `SHA-256("\0".join(sorted(all_paths)))`, **never** on `group_id` sort order, so changing settings or re-scanning can never transfer an approval to a different set of photos!
       - `quarantine_batches (batch_id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, quarantine_root TEXT NOT NULL, file_count INTEGER, total_bytes INTEGER, undone_at TEXT)`
       - `quarantine_moves (id INTEGER PRIMARY KEY, batch_id INTEGER NOT NULL, group_key TEXT, source_path TEXT NOT NULL, dest_path TEXT NOT NULL, size_bytes INTEGER, status TEXT NOT NULL, error TEXT)`
   - Set `PRAGMA busy_timeout = 15000` in `connect()` (`db.py:42-52`).
   - Threading: `open_db()` runs once at server startup; HTTP read handlers use short-lived per-request `connect()` connections; one background worker thread serializes all scan/quarantine writes.

5. **Thumbnail generator (`thumbs.py`):**
   - Imports `photodedupe.imaging` (`imaging.py:11-13`) so `.heic`/`.heif` decode natively.
   - Calls `ImageOps.exif_transpose(img)`, uses `img.draft("RGB", (480, 480))` for fast JPEG downscaling, converts to `RGB`, resizes to max `480px`, caches to disk next to DB (`.photodedupe_thumbs/<key>.jpg`, keyed on `(file_id, size_bytes, mtime)`).
   - Videos return a clean video-badge placeholder (no `ffmpeg` required).

6. **Local Web UI server, security & Look B frontend (`ui_server.py`, `photodedupe/ui_assets/`):**
   - `photodedupe ui [--db PATH] [--port 0] [--no-browser]` binds strictly to `127.0.0.1`, generates a 32-byte random session token, and opens `http://127.0.0.1:<port>/?token=<token>`.
   - **Security on ALL routes (`GET` and `POST`):**
     - Verify `Host` header matches `127.0.0.1:<port>` (blocks DNS rebinding).
     - On `GET /?token=<token>`, validate token and set an `HttpOnly; SameSite=Strict` session cookie (and strip token from URL via `history.replaceState`).
     - Every `/api/*` `GET` route requires the valid session cookie or `X-Session-Token` header; every `/api/*` `POST` route requires the `X-Session-Token` header (blocks cross-site reads AND CSRF writes from other browser tabs).
     - `/api/thumb/<file_id>` and `/api/open-folder` only accept integer DB IDs — never raw filesystem paths.
   - **Routes:**
     - `GET /`, `GET /assets/*` — Look B (Crisp Studio Lightbox) 4-step Guided Wizard + Focus Card UI, 2-button Smaller & Similar bulk flow (`Keep all originals · Recommended` / `Keep all smaller / compressed copies`) with side-by-side double-confirmation modal, and tucked-away `Settings` drawer (3 plain-language knobs + read-only keep-rule explainer).
     - `GET /api/state`, `GET/POST /api/settings` (instant re-group without re-scanning when similarity changes), `POST /api/pick-folder` (subprocess native picker + manual fallback), `POST /api/scan/{start,pause,resume}`, `GET /api/scan/status`, `GET /api/groups`, `GET /api/thumb/<file_id>`, `POST /api/groups/<group_key>/decision`, `POST /api/groups/bulk` (handles exact copies, including exact copies absorbed into near groups cleanly, and 2-button smaller & similar bulk choice), `GET /api/quarantine/plan`, `POST /api/quarantine/{apply,undo}`, `POST /api/open-folder`, `POST /api/shutdown`.

### Assumptions (explicit)
- **A1:** `tkinter` is present in standard Windows Python (used by `windows-latest`), and `osascript` is built into macOS; running the picker in a short-lived subprocess avoids main-thread Tk/Cocoa crashes, with manual path input as fallback.
- **A2:** Clearing v1 `files.phash` during v1→v2 migration is acceptable so rotated portrait photos get accurate EXIF-transposed pHashes (old exact hashes and EXIF stay intact).
- **A3:** Users on macOS/Windows will download an unsigned `--onedir` `.zip` and follow a plain 2-step first-open guide in `README.md`.

## Files to create or change

### Modified files
- `photodedupe/db.py` — Add `PRAGMA busy_timeout`, schema v2 tables (`scan_roots`, `app_settings`, `group_decisions`, `quarantine_batches`, `quarantine_moves`), `files.exif_checked`, and explicit v1→v2 migration.
- `photodedupe/inventory.py` — Skip `._*` AppleDouble files, Windows junctions, and system/`_duplicates_review` dirs; canonicalize paths; add progress/pause/cancel hooks; prune missing rows only when mounted with `dir_errors == 0`.
- `photodedupe/hashphase.py` — Replace `GROUP_CONCAT('|')` with SQL row iteration; shrink `CHUNK` to `64` with pause/cancel/progress hooks; skip premature `status='hashed'` on cancel.
- `photodedupe/exif_extract.py` — Distinguish missing/unreadable file `OSError` (excluding `UnidentifiedImageError`) from valid/corrupt images without EXIF.
- `photodedupe/metadataphase.py` — Query `exif_checked = 0`, never mark missing/disconnected files checked, shrink `CHUNK` to `64` with pause/cancel/progress hooks.
- `photodedupe/phashphase.py` — Add `ImageOps.exif_transpose` to `compute_phash`; replace time/size bucketing with deduplicated 4×16-bit MIH (`max_distance=7` default, supports `4..10`) + star verification; add pause/cancel/progress hooks.
- `photodedupe/reportphase.py` — Emit `group_key`, plain-English keeper reasons, `keep_smaller` strategy (deprioritizing `.thumbnails`/tiny thumbs first, then `+size_bytes`), JSON member storage, non-DDL transactional `save_to_db`, and settings-aware defaults.
- `photodedupe/cli.py` — Wire real `apply` (`--exact-only`, `--report`, `--undo`, `--dry-run`) and `ui` (`--port`, `--no-browser`, `--pick-folder`) subcommands; add `--max-distance` to `phash`/`report`.
- `photodedupe/logconfig.py` — Close prior handlers before clearing (`logconfig.py:21`) so Windows file handles don't leak.
- `pyproject.toml` — Add `[tool.setuptools.package-data]` to ship `photodedupe/ui_assets/*`.
- `README.md` — Document `photodedupe ui`, `photodedupe apply` / `--undo`, the updated default near-duplicate sensitivity (`7`, configurable `4/7/10`), and the 2-step Mac/Windows unsigned first-open guide.

### New files
- `photodedupe/quarantine.py` — Reversible same-drive quarantine engine with `samefile`/size/mtime pre-checks, no-overwrite moves, immediate SQLite + CSV manifest logging, and conflict-safe undo.
- `photodedupe/runner.py` — Single-writer background pipeline orchestrator (scan → hash → metadata → phash → report) with pause, resume, cancel, and drive-disconnect detection.
- `photodedupe/thumbs.py` — On-demand EXIF-transposed thumbnail generator (Pillow + `pillow-heif`) with bounded disk cache.
- `photodedupe/ui_server.py` — Stdlib `ThreadingHTTPServer` on `127.0.0.1`, `Host` + session cookie/token guard on all `/api/*` routes, subprocess folder picker helper, and JSON/thumbnail endpoints.
- `photodedupe/ui_launcher.py` — Frozen-app entry point (guards `sys.stdout`/`sys.stderr is None` under `--windowed`, resolves `sys._MEIPASS`, picks default DB path in user app-data dir, launches browser).
- `photodedupe/ui_assets/index.html` — Look B (Crisp Studio Lightbox) 4-step Guided Wizard + Focus Card UI, 2-button Smaller & Similar bulk flow with side-by-side double-confirmation modal, and tucked-away `Settings` drawer.
- `photodedupe/ui_assets/styles.css` — Look B style sheet (`#F3F5F8` canvas, `#2563EB` primary, `#0F766E` Keep, `#B45309` Quarantine, `#111827` dark photo mats).
- `photodedupe/ui_assets/app.js` — Offline vanilla JS client for folder picking, live scan polling, focus review, swap/skip, bulk double-confirmation, Settings drawer, quarantine, and undo.
- `packaging/photodedupe.spec` — PyInstaller `--onedir` spec bundling `pillow_heif` native DLLs/dylibs and `ui_assets/`.
- `.github/workflows/ci.yml` — Cross-OS CI running `ruff` and `pytest` on `windows-latest` and `macos-latest`.
- `.github/workflows/release.yml` — Tag-triggered GitHub Release build creating `photodedupe-macos-arm64.zip` and `photodedupe-windows-x64.zip` with a frozen `.heic` decode smoke test (executed in `## Go live`).
- `tests/test_quarantine.py` — Unit tests for apply safety (`samefile`, mtime change, no-overwrite, double-apply, rescan after apply/undo, legacy v1 DB root fallback, undo conflict handling).
- `tests/test_ui_server.py` — HTTP API + security tests (`Host` & token enforcement on `GET` and `POST`, `127.0.0.1` binding, `.heic` + rotated portrait thumbnails, Settings instant re-group, `group_key` approval invalidation, bulk `keep_original` vs `keep_smaller`, quarantine + undo round-trip).
- `tests/test_runner.py` — Pause/resume/cancel, simulated drive-disconnect, and corrupt-image-is-not-disconnect tests.

## Edge cases and failure modes

- **4 MB original vs. 180 KB WhatsApp copy saved months later (including rotated portraits):** 4×16-bit MIH (`d <= 7` default) + `ImageOps.exif_transpose` during `compute_phash` catches them regardless of size, date, or EXIF rotation.
- **Chaining of dark/flat/blank photos or thousands of identical pHashes:** Identical 64-bit hashes are deduplicated into one MIH node before lookup; star verification requires every removed photo to be directly within `max_distance` of the keeper.
- **Approvals jumping to another group when Settings change:** `group_decisions` is keyed on `group_key` (hash of sorted member paths), never on `group_id` sort order.
- **Same physical file scanned twice (overlapping folders, case variants, junctions):** `inventory.py` canonicalizes paths and skips junctions; `quarantine.py` verifies `not os.path.samefile(src, keep_path)` and checks `size_bytes` + `mtime` before every move.
- **"Keep smaller" accidentally keeping a `.thumbnails` cache file:** `keep_smaller` deprioritizes `.thumbnails`/`Cache` and tiny files `< 30 KB` before choosing the smallest real copy, plus requires the side-by-side double-confirmation modal.
- **Corrupt image vs. disconnected drive:** `UnidentifiedImageError` (subclass of `OSError`) is treated as corrupt image (skipped cleanly), whereas `FileNotFoundError` / `root.exists() == False` pauses the scan calmly without marking files `exif_checked = 1`.
- **No silent overwrites during Quarantine or Undo:** Never calls `os.replace` or overwriting POSIX `os.rename`; quarantine appends ` (1)` on collision, and undo skips any path now occupied by a different file with a clear warning.
- **Old v1 database upgrade:** `db.py` explicitly migrates `files` (`ALTER TABLE ADD COLUMN exif_checked`), recreates derived `report` with new columns, clears old non-transposed `phash` values, and `quarantine.py` infers per-drive roots when `scan_roots` is empty.
- **Localhost security:** Strict `127.0.0.1` bind, `Host` header check, session cookie + `X-Session-Token` on all `/api/*` `GET` and `POST` routes, integer IDs only on file/folder endpoints.
- **Exact copies folded into a near group (`reportphase.py:172-179`):** `report` records exact-subgroup metadata so bulk "Approve exact copies" handles exact copies transparently and tests explicitly verify the overlap case.

## Slices

### Slice 1 — Cross-OS engine hardening, schema v2 & WhatsApp different-size matching
- **Depends on:** none
- **Files:** `photodedupe/db.py`, `photodedupe/inventory.py`, `photodedupe/hashphase.py`, `photodedupe/exif_extract.py`, `photodedupe/metadataphase.py`, `photodedupe/phashphase.py`, `photodedupe/reportphase.py`, `photodedupe/logconfig.py`, `tests/test_inventory.py`, `tests/test_hashing.py`, `tests/test_metadata.py`, `tests/test_phash.py`, `tests/test_report.py`
- **Observable outcome:** Engine upgrades v1 DBs cleanly, catches 4 MB originals vs. 180 KB WhatsApp copies (including EXIF-rotated portraits) without chaining unrelated photos, skips `._*`/junctions/`_duplicates_review/`, handles `|` in filenames, protects `metadata` on missing files, and emits `group_key`, plain-English keeper reasons, and safe `keep_smaller` mode.
- **Pass/fail checks:**
  1. Test: 4 MB EXIF portrait JPEG + 180 KB rotated-baked stripped-EXIF WhatsApp copy with mtime 90 days later are grouped as `near`, while two unrelated blank/burst images stay separate or respect star distance.
  2. Test: `._IMG_001.JPG`, files in `_duplicates_review/`, and corrupt images are handled safely (corrupt image does not trigger drive-disconnect; missing file is NOT marked `exif_checked=1`).
  3. Test: path with `|` round-trips intact through `hashphase.duplicate_groups` and `reportphase.build_report`.
  4. Test: `keep_smaller` picks a 180 KB WhatsApp copy over a 4 MB original, yet refuses to pick a 4 KB `.thumbnails` file over real photos; `group_key` changes if membership changes.
  5. Test: opening a pre-populated v1 SQLite database auto-migrates cleanly to v2 without error.
  6. `ruff check .`, `ruff format --check .`, and `pytest -q` all pass.

### Slice 2 — Reversible quarantine & undo engine + `photodedupe apply` CLI
- **Depends on:** Slice 1
- **Files:** `photodedupe/quarantine.py`, `photodedupe/cli.py`, `tests/test_quarantine.py`
- **Observable outcome:** `photodedupe apply` safely quarantines only explicitly approved groups (or `--exact-only` / `--report`) into `<source_root>/_duplicates_review/` with immediate SQLite + CSV manifest logging, and `photodedupe apply --undo` restores them without overwriting.
- **Pass/fail checks:**
  1. `apply --exact-only` moves exact duplicates into `_duplicates_review/` and leaves unreviewed `near` groups untouched; default `apply` moves only `group_decisions.status == 'approved'`.
  2. Safety guard tests: overlapping roots (`samefile`), modified-since-scan (`mtime`/`size_bytes` mismatch), and attempting to move the last copy of a group all refuse safely without moving originals.
  3. Destination collision appends ` (1)` without overwriting; running `apply` twice is idempotent; rescanning after `apply` and after `--undo` stays consistent.
  4. `apply --undo` restores all moved files; if another file occupies `original_path`, undo skips it with a warning rather than overwriting.
  5. Legacy v1 DB with no `scan_roots` row still computes a valid `_duplicates_review` destination per drive.
  6. `ruff` and `pytest -q` pass.

### Slice 3 — Interruptible runner, thumbnailer & secured local HTTP API (`ui_server.py`)
- **Depends on:** Slice 1, Slice 2
- **Files:** `photodedupe/runner.py`, `photodedupe/thumbs.py`, `photodedupe/ui_server.py`, `photodedupe/inventory.py`, `photodedupe/hashphase.py`, `photodedupe/metadataphase.py`, `photodedupe/phashphase.py`, `photodedupe/cli.py`, `tests/test_runner.py`, `tests/test_ui_server.py`
- **Observable outcome:** `photodedupe ui --no-browser` serves secured JSON + thumbnail APIs over `127.0.0.1`, supporting live scan/pause/resume, drive-disconnect detection, instant Settings re-grouping, EXIF-transposed `.heic`/`.jpg` thumbnails, subprocess folder picking, bulk decisions, quarantine, and undo.
- **Pass/fail checks:**
  1. `GET /api/*` without valid session cookie/token or wrong `Host` header returns `403`; `POST /api/*` without `X-Session-Token` returns `403`; server binds strictly to `127.0.0.1`.
  2. `GET /api/thumb/<id>` returns upright JPEG bytes for both an EXIF-rotated `.jpg` and a synthetic `.heic` image, caches on disk, and returns a clean placeholder for corrupt/missing files.
  3. `runner` pauses cleanly between chunks (`CHUNK=64`) and resumes cleanly; missing drive root pauses with the calm disconnected-drive error; corrupt image does not pause the scan.
  4. `POST /api/settings` (`similarity_distance: 4 | 7 | 10`) persists in `app_settings` and re-groups immediately without re-scanning; stale approvals whose `group_key` changed revert to `pending`.
  5. Full API round-trip (scan → groups → bulk `keep_original` & `keep_smaller` including exact-folded-into-near case → apply → undo) passes and restores all files.
  6. `ruff` and `pytest -q` pass.

### Slice 4 — Look B Local Web UI (`photodedupe ui`)
- **Depends on:** Slice 3
- **Files:** `photodedupe/ui_assets/index.html`, `photodedupe/ui_assets/styles.css`, `photodedupe/ui_assets/app.js`, `pyproject.toml`, `tests/test_ui_server.py`
- **Observable outcome:** `photodedupe ui` opens the Look B Crisp Studio Lightbox 4-step wizard in the browser with focus-card review, 2-button Smaller & Similar bulk flow + side-by-side double-confirmation modal, tucked-away `Settings` drawer, quarantine, and undo — 100% offline.
- **Pass/fail checks:**
  1. `GET /` and `GET /assets/*` serve cleanly from both source checkout and wheel/editable install (`package-data` verified).
  2. Zero external URLs (`http://`, `https://`, CDNs) in `photodedupe/ui_assets/*`.
  3. Voice check: main 4-step wizard has zero banned jargon (`SHA-256`, `pHash`, `Hamming`, `SQLite`, `EXIF`, `Delete` button) and displays *"Near-duplicate matching covers photos; videos are matched byte-for-byte."* (technical explanations appear only inside the tucked-away `Settings` drawer).
  4. Settings drawer exposes only the 3 plain-language knobs (`Strict 4 / Balanced 7 / Loose 10`, `USB 4 / Balanced 8 / Fast 16`, `Near matching On/Off`) + read-only keep-rule explainer.
  5. Live smoke test against throwaway photos verifies Step 1 → Step 2 → Step 3 (2-button bulk + double-confirmation modal) → Step 4 (Quarantine + Undo).

### Slice 5 — Cross-OS CI, desktop launcher & PyInstaller bundle spec
- **Depends on:** Slice 4
- **Files:** `photodedupe/ui_launcher.py`, `packaging/photodedupe.spec`, `.github/workflows/ci.yml`, `.github/workflows/release.yml`, `README.md`
- **Observable outcome:** Cross-OS CI runs `ruff` + `pytest` on `windows-latest` and `macos-latest`, PyInstaller spec builds a working `--onedir` desktop bundle with verified `.heic` decode, and `README.md` documents `photodedupe ui`, `apply`/`--undo`, and the unsigned 2-step first-open guide.
- **Pass/fail checks:**
  1. `ui_launcher.py` starts cleanly when `sys.stdout` and `sys.stderr` are `None` (tested in pytest) and resolves assets via `sys._MEIPASS` when frozen.
  2. Local PyInstaller build on Windows passes a frozen smoke test decoding a `.heic` image and serving `GET /api/state`.
  3. `.github/workflows/ci.yml` is valid and runs `ruff` + `pytest` on both `windows-latest` and `macos-latest`.
  4. `README.md` documents `photodedupe ui`, `apply`/`--undo`, the updated `phash` sensitivity (`7`, configurable `4/7/10`), and the 2-step Mac Gatekeeper / Windows SmartScreen guide.

## Test strategy & end-to-end demo

- **Unit & integration tests (`pytest`):** Synthetic `PIL.Image` + `pillow_heif` images inside `tmp_path` (zero real personal data); every test fixture explicitly closes SQLite connections to avoid Windows file-lock errors.
- **Cross-OS CI:** GitHub Actions on `windows-latest` and `macos-latest` (`ruff check`, `ruff format --check`, `pytest -q`).
- **One end-to-end demo that proves it works:**
  1. Build a throwaway folder containing: two byte-identical copies of `beach.jpg`, a 4 MB EXIF-rotated portrait `trip.jpg` + a 180 KB rotation-baked EXIF-stripped `WhatsApp Images/IMG-WA001.jpg` dated 60 days later, an iPhone `.heic` + resized `.jpg` pair, two unrelated burst/blank photos, one corrupt `.jpg`, one `._ghost.jpg` AppleDouble file, and one `.thumbnails/tiny.jpg`.
  2. Run `photodedupe ui --db <tmp>/demo.sqlite` (or launch the packaged bundle).
  3. Pick the folder → click **Start read-only scan** → watch all 4 stages complete (skipping `._ghost.jpg`, tolerating the corrupt `.jpg` without pausing).
  4. In Step 3 Review: see exact + portrait WhatsApp + `.heic` thumbnails side-by-side with plain keeper reasons, verify burst/blank photos weren't falsely chained, open `Settings` to test switching `Strict (4)` / `Balanced (7)` instant re-grouping, and click **Keep all originals · Recommended** (and **Keep all smaller / compressed copies**) to confirm the side-by-side double-confirmation modal.
  5. Confirm keeping originals → Step 4 **Move to quarantine** → verify only extras moved into `_duplicates_review/` and all originals stayed intact → click **Undo last move** → verify every file is back in its exact original path.

## Go live

*(Executed only during `/ship` after `/check` passes and on explicit user approval — never during `/build`.)*

1. Tag a release (e.g. `v0.2.0`) and push the tag to `origin`.
2. `.github/workflows/release.yml` builds `--onedir` bundles on `macos-latest` (`arm64`) and `windows-latest` (`x64`), runs the frozen `.heic` + `/api/state` smoke test on each OS, and uploads `photodedupe-macos-arm64.zip` and `photodedupe-windows-x64.zip` to the GitHub Release.
3. Verify the Release notes include the plain 2-step first-open guide for unsigned Mac/Windows downloads.
4. *(Optional later)* Publish wheel/sdist to PyPI so CLI users can run `uvx photodedupe ui`.

## One-way doors

1. **SQLite schema v2 + portrait pHash refresh** (`scan_roots`, `app_settings`, `group_decisions` keyed by `group_key`, `quarantine_batches`, `quarantine_moves`, `files.exif_checked`, and clearing old non-EXIF-transposed v1 `files.phash` rows on upgrade so portrait WhatsApp copies match accurately) — existing v1 DBs auto-migrate forward cleanly, but older versions won't read the new tables and v1 DBs will re-run the `phash` step once.
   `Confirmed: yes`
2. **Per-drive quarantine folder layout & undo contract** — moving approved extras into `<source_root>/_duplicates_review/<relative_path>` on the same drive they came from, logged immediately to both SQLite (`quarantine_moves`) and `<source_root>/_duplicates_review/applied_log.csv` (no `--quarantine-dir` cross-drive copy option in v1).
   `Confirmed: yes`
3. **Unsigned browser-launched desktop bundles** (`photodedupe-macos-arm64.zip` and `photodedupe-windows-x64.zip`) opening the user's default browser + subprocess native folder picker (instead of a `pywebview` native window or paid signed installers in v1).
   `Confirmed: yes`

## Pre-mortem

*"It's three months on and this failed. Why?"* *(Incorporates independent Claude Sonnet pre-mortem review.)*

1. **Wrong file moved or overwritten (group renumbering, overlapping roots, cache thumbnails, or overwriting rename).**
   *Mitigation:* Key `group_decisions` on `group_key` (member-path hash), never sort-order `group_id`; check `samefile`, `size_bytes`, and `mtime` before every move; never call `os.replace` or overwriting POSIX `os.rename`; deprioritize `.thumbnails`/tiny files in `keep_smaller`; require double-confirmation modal for both bulk choices.
2. **PyInstaller bundle silently fails to open iPhone `.heic` photos or crashes under `--windowed` / Tk worker threads.**
   *Mitigation:* Explicit `pillow_heif` native-library collection in `packaging/photodedupe.spec`, `sys.stdout`/`sys.stderr` guard in `ui_launcher.py`, subprocess-isolated folder picker (main-thread safe on Mac/Windows), and a mandatory frozen `.heic` smoke test in `.github/workflows/release.yml`.
3. **USB drive disconnects or portrait WhatsApp copies fail to match / chain false positives.**
   *Mitigation:* `ImageOps.exif_transpose` during `compute_phash`, deduplicated 4×16-bit MIH + star verification, `exif_checked` tracking + `UnidentifiedImageError`-safe disconnect detection, and `CHUNK=64` pause/cancel responsiveness.

## Risks and open questions

- **Intel Macs (`x86_64`):** GitHub Actions `macos-latest` builds Apple Silicon (`arm64`) only; Intel Mac users run via Rosetta 2 or `pip`/`uvx` unless an Intel runner is added later.
- **Very large groups (10+ copies of one photo):** CSS grid wraps cleanly to multiple rows while keeping the chosen keeper pinned first.
- **Very large collections with `Loose (10)` sensitivity:** Benchmarked at ~6.7s on 50,000 unique hashes; if a 200k-photo collection slows down in Loose mode, we can display a brief "Re-grouping..." spinner in the Settings drawer.
