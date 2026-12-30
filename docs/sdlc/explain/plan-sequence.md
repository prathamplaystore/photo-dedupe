Feature: local-web-ui

**What this shows:** The main local user journey across the browser UI, local Python server, SQLite database, and disk — from picking folders and read-only scanning through visual review, Settings re-grouping, quarantine, and undo.
**Worth noticing:** Photos stay untouched until Step 4, and approvals are keyed to each group's exact set of file paths (`group_key`) so changing Settings sensitivity resets affected groups instead of moving the wrong photo.
**Missing from this view:** Failure and CLI paths — mid-scan USB drive disconnects, corrupt-image skipping, v1 database upgrades, and `photodedupe apply` CLI flags (covered in `plan.md`).

## 1. Pick folders, read-only scan, and visual review

```mermaid
sequenceDiagram
    participant User
    participant Browser
    participant Server
    participant SQLite
    participant Disk

    User->>Browser: Click Pick folder
    Browser->>Server: Open native OS folder picker
    Server-->>Browser: Return real folder path
    User->>Browser: Click Start read-only scan
    Browser->>Server: Start 4-stage read-only scan
    Server->>Disk: Read photos and videos (no writes)
    Server->>SQLite: Save index and duplicate groups
    Server-->>Browser: Show side-by-side thumbnails and keeper cues

    alt 2-button bulk review (or swap/skip)
        User->>Browser: Click Keep originals or Keep smaller
        Browser-->>User: Show side-by-side double-confirmation modal
        User->>Browser: Confirm choice
        Browser->>Server: Submit approved decisions
        Server->>SQLite: Save approvals keyed by exact file paths
    else Change sensitivity in Settings
        User->>Browser: Pick Strict, Balanced, or Loose
        Browser->>Server: Re-group in SQLite without re-scanning
    end

    Note over Server,Browser: Changed groups get new keys and reset to pending
```

## 2. Move to quarantine and undo

```mermaid
sequenceDiagram
    participant User
    participant Browser
    participant Server
    participant SQLite
    participant Disk

    User->>Browser: Review quarantine plan and click Move to quarantine
    Browser->>Server: Apply approved moves (with session token)

    loop Each approved extra file
        Server->>Disk: Check keeper exists, not same file, size and mtime match
        Server->>Disk: Move to same-drive _duplicates_review/ (no overwrite)
        Server->>SQLite: Commit move immediately
        Server->>Disk: Append move to applied_log.csv
    end

    Server-->>Browser: Confirm moved count, space freed, and show Undo
    User->>Browser: Click Undo last move
    Browser->>Server: Restore last batch (with session token)
    Server->>Disk: Move files back to original paths (skip if occupied)
    Server->>SQLite: Mark batch undone
    Server-->>Browser: Confirm restored files and any skipped conflicts
```

## Key safety checkpoints

- **Local-only access:** The server binds only to `127.0.0.1`, checks the `Host` header, and requires a session token on API requests, with zero network or cloud calls.
- **Read-only scanning:** Scanning never modifies or moves files, skips macOS `._*` AppleDouble files, symlinks/junctions, and `_duplicates_review/`, and pauses cleanly if a drive disconnects.
- **Double confirmation on bulk choices:** Both **Keep all originals** and **Keep all smaller / compressed copies** require a side-by-side confirmation modal, and "Keep smaller" still avoids picking `.thumbnails` or tiny cache files over real photos.
- **Path-locked approvals:** Decisions are keyed on the exact sorted set of file paths in a group (`group_key`), never display order, so changing Settings sensitivity or re-scanning never carries an approval onto a different photo set.
- **Per-file pre-move checks:** Before every move, the server verifies the keeper still exists on disk, is not the same physical file, and that the file's size and modified time still match the scan.
- **No deletion and no overwrites:** Approved extras only move into `<source_root>/_duplicates_review/` on the same drive using collision-safe names, keeping at least one copy in every group.
- **Crash-safe undo:** Each move is recorded immediately in SQLite and `applied_log.csv`; Undo restores files to their original paths and skips any path now occupied by another file instead of overwriting it.
