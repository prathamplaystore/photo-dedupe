Feature: local-web-ui
Status: Ready to publish (awaiting user approval before every publishing step)
Version: 2.0.0 (preserving origin/main 4f0ecee as v1.0.0 first)
Branch: t3/photo-dedupe-ux-overview (HEAD 3805e03)
Gates: 5/5 PASS (review, qa, security, looks, claude)
Live actions taken so far: None (no tags, releases, merges, PR changes, or repo description edits yet)
Next step: User confirmation on publishing actions 1–5

## Summary of change

Adds a 100% offline, local-only Mac and Windows Web UI (`photodedupe ui`) on top of the existing Python/SQLite deduplication engine, with reversible same-drive quarantine + undo, multi-folder scanning (1–10 folders or drives), different-size WhatsApp near-duplicate matching, a tucked-away 3-knob Settings drawer, unsigned desktop release bundles, and an everyday-user-first `README.md` with a synthetic UI screenshot (`docs/web-ui-review.png`).

Key commits on `t3/photo-dedupe-ux-overview`:
- `504a712` — Schema v2 + v1→v2 migration, AppleDouble/junction skip, EXIF-transposed pHash + 4×16-bit MIH + star verification, plain keeper reasons.
- `b1d39d5` — Reversible same-drive `_duplicates_review/` quarantine, no-overwrite moves, conflict-safe undo, `photodedupe apply` CLI.
- `41ecf7c` — Interruptible single-writer `ScanRunner`, EXIF-transposed `.heic`/`.jpg` thumbnail cache, `127.0.0.1` `ThreadingHTTPServer` with `Host` + session token/CSRF guards and subprocess folder picker.
- `3481f04` — Look B (Crisp Studio Lightbox) offline UI (`photodedupe/ui_assets/`) with 4-step Guided Wizard, 2-button Smaller & Similar double-confirmation modal, and Settings drawer.
- `beb1f31` — Desktop launcher (`ui_launcher.py`), PyInstaller spec (`packaging/photodedupe.spec`), cross-OS CI (`.github/workflows/ci.yml`), and release workflow (`.github/workflows/release.yml`).
- `6e81e18` — Fixed all 8 blocking findings from `/check` #1 and applied live-demo UI polish.
- `1483d12` — Multi-folder Step 1 UI, crash-safe `'moving'` undo recovery, and preservation of hand-picked `strategy='manual'` keepers.
- `3805e03` — Enforced `size_bytes` check on undo retries, guarded initial folder hydration & async picker index in `app.js`, bumped version to `2.0.0`, added synthetic `docs/web-ui-review.png`, and rewrote `README.md` for non-techies first.

## Gate & test status (verified on `3805e03`)

- **Lint:** `.venv\Scripts\ruff.exe check .` → `All checks passed!`
- **Format:** `.venv\Scripts\ruff.exe format --check .` → `35 files already formatted`
- **JS syntax:** `node --check photodedupe/ui_assets/app.js` → PASS (exit 0)
- **Tests:** `.venv\Scripts\python.exe -m pytest -q` → `89 passed in 5.16s`
- **CLI version:** `.venv\Scripts\photodedupe.exe --version` → `photodedupe 2.0.0`
- **Local rehearsal / smoke test:** `.venv\Scripts\python.exe -m photodedupe.ui_launcher --smoke-test` → `smoke-test OK: HEIC decode + localhost UI verified`
- **GitHub Actions CI (`52823295698` on `3805e03`):** `test (windows-latest)` passed in 54s; `test (macos-latest)` timed out acquiring a hosted macOS arm64 runner due to GitHub Actions runner capacity (zero code/test failures; previous commit `1483d12` passed on both `windows-latest` and `macos-latest`).
- **Frozen desktop bundles:** `.github/workflows/release.yml` builds `--onedir` PyInstaller bundles on `macos-latest` (`arm64`) and `windows-latest` (`x64`) and runs the frozen `--smoke-test` (`.heic` decode + localhost API) before attaching `photodedupe-macos-arm64.zip` and `photodedupe-windows-x64.zip` to the GitHub Release.
- **Check reports (all `Feature: local-web-ui`):**
  - `docs/sdlc/review.md` — **PASS** (0 Critical, 0 Major, 2 Minor; fresh on `3805e03`)
  - `docs/sdlc/qa.md` — **PASS** (0 Blocker, 0 Major, 4 Minor; independent E2E/Playwright on `1483d12` + direct full verification on `3805e03`)
  - `docs/sdlc/security.md` — **PASS** (0 Critical, 0 High, 0 Medium; 5 Low, 3 Informational)
  - `docs/sdlc/looks.md` — **PASS** (0 blocking findings; Look B contrast, offline, voice, and multi-folder layout verified)
  - `docs/sdlc/check-claude.md` — **PASS** (independent Claude review of `3805e03`)

## Migration & rollback notes

- **SQLite schema v1 → v2:** Opening an existing v1 `photodedupe.sqlite` automatically adds `files.exif_checked`, `scan_roots`, `app_settings`, `group_decisions`, `quarantine_batches`, and `quarantine_moves`, and clears old non-EXIF-transposed `files.phash` values so portrait WhatsApp copies re-hash accurately once. No photos on disk are touched during migration.
- **Quarantine & undo rollback:** Every quarantine move is logged immediately to SQLite (`quarantine_moves`) and `<source_root>/_duplicates_review/applied_log.csv` without overwriting existing files. Users can reverse the last batch in one click via **Undo last move** in the UI or `photodedupe apply --undo` in the CLI.
- **Release rollback:** Tagging `origin/main` (`4f0ecee`) as `v1.0.0` before merging preserves the exact CLI-only v1 codebase and GitHub Release so CLI users can always install or roll back to `v1.0.0`.

## Conventional commit message (for committing check & ship docs)

```text
docs: record /check reports and /ship checklist for local-web-ui v2.0.0

Add the passing check reports (review, qa, security, looks, claude) and
the v2.0.0 ship checklist for the local-web-ui release.
```

*(Note: `TODOS.md` stays local and gitignored in this public repo per `4f0ecee`.)*

## Go live sequence (held for explicit user approval)

1. **Preserve `v1.0.0` first (before any merge to `main`):** Create annotated tag `v1.0.0` on `origin/main` (`4f0ecee`), push tag `v1.0.0`, and publish GitHub Release `"v1.0.0 — command-line version"` (source only, no binaries, short techie note + note that v2 adds the desktop app).
2. **Commit check/ship docs + merge to `main`:** Commit `docs/sdlc/{review,qa,security,looks,check-claude,ship,build-notes}.md` on `t3/photo-dedupe-ux-overview`, add annotated tag `sdlc/local-web-ui`, push branch + tag, and merge `t3/photo-dedupe-ux-overview` into `main` (or open a PR if preferred).
3. **Old PR #1 (`maintain/dead-code-2026-12-28`):** Close PR #1 (recommended — `VIDEO_EXTENSIONS` is now actively used in `photodedupe/thumbs.py` and `photodedupe/ui_server.py`) or leave it open.
4. **Publish `v2.0.0` release:** Create and push annotated tag `v2.0.0` on `main` to trigger `.github/workflows/release.yml`, wait for both `macos-latest` and `windows-latest` jobs to finish, and verify both `photodedupe-macos-arm64.zip` and `photodedupe-windows-x64.zip` appear on the `v2.0.0` GitHub Release page.
5. **Update GitHub repo description:** Set repo description to `"Clean up duplicate photos safely: a free Mac and Windows app, no terminal needed. Never deletes; everything can be undone."`
