Feature: local-web-ui
Decision: BUILD
For: Everyday Mac and Windows users cleaning messy photo folders and external drives
Problem: Exact and smaller WhatsApp-recompressed duplicates pile up across folders, and cleaning them safely without a terminal is painful
Scope: 100% local offline web UI (photodedupe ui), visual review, reversible quarantine + undo, and unsigned Mac/Windows downloads
Appetite: A few days
Next stage: /design

## Press release (launch day)

**For** everyday Mac and Windows users drowning in years of messy photo folders, phone dumps, and external drives.
**Problem:** Byte-identical copies and smaller, compressed duplicates from WhatsApp and messaging apps pile up across drives, wasting gigabytes — and cleaning them by hand takes days while auto-delete tools feel too risky for family photos.
**What it does:** `photodedupe` runs 100% locally on your machine with zero cloud or AI uploads, groups exact and different-size near-duplicate photos with side-by-side thumbnails, explains why it recommends keeping the full-quality original, and safely moves approved extras into a reversible quarantine folder.
**How to start:** Download the Mac or Windows app from GitHub Releases (or run `photodedupe ui`), pick 1–2 photo folders, and click Scan.
**Customer quote:** *"I finally cleaned 12 GB of old phone backups and blurry WhatsApp copies off my external drive without touching a terminal or worrying I'd lose the original family photo."*

## FAQ (sceptic review)

1. **Is it really private and safe — could it upload my photos or delete the only copy of a picture?**
   No network calls, no cloud services, and no LLM/AI APIs. Scanning is strictly read-only. Every duplicate group is guaranteed to keep at least one copy, and clicking Apply only moves approved extras into a `_duplicates_review/` quarantine folder with a full undo log — nothing is ever permanently deleted by the app.

2. **What about videos and iPhone Live Photos — will users think it missed things?**
   Byte-identical videos (`.mp4`, `.mov`, etc.) are caught via SHA-256. Video near-duplicate matching and iPhone Live Photo (`.heic` + `.mov`) pairing are out of scope for v1, so the UI states plainly that near-duplicate matching covers photos while videos are matched byte-for-byte.

3. **Why would someone click past an unsigned Mac Gatekeeper / Windows SmartScreen warning instead of using Apple Photos Duplicates or Czkawka?**
   `photodedupe` owns the messy-folders and external-drives niche that Apple Photos does not manage, handles different-size recompressed copies (like WhatsApp forwards vs. original camera files) with clear visual proof of which copy has EXIF and higher quality, and stays approachable with reversible quarantine and an honest 2-step first-open guide in the README. Paid signing certificates stay out of v1 until real adoption justifies the annual cost.

## Decision

**BUILD** — The core read-only SQLite engine already exists and is tested on 100k+ files. Adding a 100% local web UI, reversible quarantine with undo, Mac edge-case fixes, and automated Mac/Windows GitHub Release builds closes the exact gap stopping everyday users from finishing a cleanup, all within a few-days appetite and $0 running cost.

## Problem

Everyday Mac and Windows users with messy photo folders and external drives cannot easily find both byte-identical duplicates and smaller recompressed copies (such as WhatsApp forwards), visually verify them, and safely clear them out without using a terminal or risking permanent deletion.

## Appetite

**A few days** — fixed scope budget for v1; anything beyond the core scan → visually review → quarantine/undo loop is cut.

## In scope (Kept in v1)

- Local web UI (`photodedupe ui`) served on `127.0.0.1`, 100% offline with zero cloud or LLM usage
- Guided folder picker for 1 folder or 2 drives, plus one-click scan/resume with live phase progress
- Catching both exact duplicates and different-size near-duplicates (e.g. a full-size camera photo vs. a smaller WhatsApp-recompressed copy)
- Visual review screen with side-by-side thumbnails (including iPhone `.heic`), file size and keeper-reason labels (EXIF, size, folder), and click-to-swap overrides
- Explicit **Move to Quarantine** (`apply`) moving only approved extras into `_duplicates_review/` with a manifest log and one-click **Undo**
- Cross-platform Mac and Windows fixes (skip macOS `._*` AppleDouble files, safe cross-OS path handling, safe SQLite grouping without `|` delimiter fragility)
- Unsigned Mac and Windows double-click downloads built via GitHub Actions on Releases, paired with a clear 2-step first-open guide
- Existing CLI commands (`scan`, `hash`, `metadata`, `phash`, `report`) kept working alongside `photodedupe ui` and `photodedupe apply`

## Out of scope (Cut from v1)

- Paid Apple Developer or Windows code-signing certificates
- Permanent file deletion anywhere in the app
- Video near-duplicate detection and video thumbnail previews (exact duplicate videos still match by SHA-256)
- iPhone Live Photo (`.heic` + `.mov`) pairing
- Bundled `ffmpeg`/`ffprobe` binary (remains optional if installed)
- GUI for the "backup unique files before formatting" script (`scripts/backup_unique_d.py` stays CLI-only)
- Direct editing of Apple Photos `.photoslibrary` internals
- Custom folder-rule editor in the UI (built-in sensible rules only)

## Success criteria

1. A non-technical user on macOS or Windows can download the release, follow the 2-step first-open guide, and launch the local UI without opening a terminal.
2. Picking 1 folder or 2 drives runs the full pipeline with live progress and cleanly resumes after stopping mid-scan.
3. On a test set containing byte-identical copies and a smaller, EXIF-stripped WhatsApp-style recompressed copy of an original photo (including `.heic`), the UI groups them, displays side-by-side thumbnails, explains why the original is recommended to keep, and lets the user override the choice.
4. Clicking **Move to Quarantine** moves only the approved extras into `_duplicates_review/`, preserves at least one copy of every group, writes a log, and **Undo** restores the moved files to their original paths.
5. Zero network requests are made during scanning, review, quarantine, or undo, and existing CLI tests plus new cross-platform Mac/Windows tests pass in CI.

## Feature slug

`local-web-ui`

## Chosen direction and why the others lost

- **Chosen — Local Web UI on existing Python engine + GitHub Actions Mac/Windows builds:** Reuses the proven 100k-file SQLite/Pillow/`pillow-heif` engine, gives identical visual thumbnail review on Mac and Windows, keeps running cost at $0, and fits a few-days appetite.
- **Rejected — CLI + static HTML report only:** Still requires terminal commands to scan and quarantine, leaving non-techies out.
- **Rejected — Tauri / Electron desktop rewrite:** Rewriting the media pipeline or bundling Python as a sidecar adds heavy build complexity beyond a few-days appetite with no meaningful v1 UX win.
- **Rejected — Paid signed installers in v1:** Adds ~$100+/year certificate costs and signing setup before proving everyday user demand.
