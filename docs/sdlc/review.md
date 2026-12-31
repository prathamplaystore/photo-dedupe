Feature: local-web-ui
Verdict: PASS
Ready to ship: Yes — 0 Critical, 0 Major, 2 Minor (previous Major finding in `photodedupe/quarantine.py` is resolved and verified by regression test).

## Summary

Independent final `/check` review of commit `3805e03` (`photodedupe/quarantine.py`, `photodedupe/ui_assets/app.js`, `photodedupe/__init__.py`, `pyproject.toml`, `packaging/photodedupe.spec`, `README.md`, `docs/web-ui-review.png`, `tests/test_quarantine.py`) against `docs/sdlc/plan.md` and `docs/sdlc/design.md`.

Why this change is clean and ready to ship:
- **Previous blocking Major fixed (`photodedupe/quarantine.py:1161-1191`):** The `actual_size != size_bytes` check was moved out of the `if move_status == "moving":` branch and now runs unconditionally for all candidate rows (`'moved'`, `'moving'`, `'undo_conflict'`) immediately before `_move_without_overwrite(dest_path, source_path, allow_rename=False)`. Retrying `undo_batch()` after a size-mismatch conflict can no longer bypass the guard, and even already-`'moved'` rows or mid-move crashes whose `source_path` is later cleared are now size-verified before restore. `tests/test_quarantine.py:913-919` directly covers the second retry path.
- **README & screenshot privacy / accuracy (`README.md`, `docs/web-ui-review.png`):** Zero real personal paths, personal names, or email addresses appear in `README.md` or the embedded synthetic screenshot (`docs/web-ui-review.png` uses generic placeholder paths `/Users/alex/...` and `/Volumes/ExternalBackup/...` with a synthetic illustration). Voice matches `docs/sdlc/design.md` (calm, plain, non-jargon, includes the exact video vs. photo near-duplicate note and Mac/Windows unsigned first-open steps). All relative links (`docs/web-ui-review.png`, `dedupe_spec.md`, `CONTRIBUTING.md`, `LICENSE`, `scripts/name_size_match.py`, `scripts/backup_unique_d.py`) exist, and download zip filenames match `.github/workflows/release.yml`.
- **UI folder hydration & picker guard (`photodedupe/ui_assets/app.js:168-179,275-286`):** `refreshState()` avoids overwriting folder paths already typed by the user before the initial `/api/state` response arrives (with `renderFolderList()` already invoked synchronously at line 973), and `pickFolderAt()` guards against index drift when folder cards are added/removed while the native picker dialog is open.
- **Version consistency:** Synchronized cleanly at `2.0.0` across `photodedupe/__init__.py:8`, `pyproject.toml:7`, and `packaging/photodedupe.spec:100`.

Verification run on `HEAD` (`3805e03`):
- `.venv\Scripts\ruff.exe check .` → `All checks passed!`
- `.venv\Scripts\ruff.exe format --check .` → `35 files already formatted`
- `node --check photodedupe/ui_assets/app.js` → exit 0
- `.venv\Scripts\python.exe -m pytest -q` → `89 passed in 3.76s`

---

## Findings

### Critical

None.

### Major

None.

### Minor (non-blocking)

1. **0-byte rows skip undo size verification (`photodedupe/quarantine.py:1163`)**
   - `if size_bytes > 0:` skips the `os.path.getsize(dest_path) != size_bytes` check when a recorded move has `size_bytes == 0`; checking `m["size_bytes"] is not None` would also guard against a non-empty file replacing a recorded 0-byte file. Low impact because real photos/videos are non-empty.
2. **Same-length add+remove race in `pickFolderAt()` (`photodedupe/ui_assets/app.js:281`)**
   - Checking `state.folders.length === beforeLen` protects against simple removals/additions while the OS picker dialog is open, though removing one card and adding another before the dialog closes preserves length and could still write to a shifted index. Harmless, no crash or data loss.
