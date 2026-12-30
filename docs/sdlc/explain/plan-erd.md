Feature: local-web-ui

This ERD shows the seven SQLite schema v2 tables planned for the local web UI, expanding the v1 `files` and `report` tables with scan roots, settings, review decisions, and quarantine/undo logs.
Worth noticing: `group_decisions` is keyed by `group_key` (a SHA-256 hash of sorted member paths) rather than the rebuilt `report.group_id`, so re-scanning or changing similarity settings can never transfer an approval to a different set of photos.
Missing from the plan: explicit SQL `FOREIGN KEY` clauses and secondary indexes (such as on `report.group_key` and `quarantine_moves.batch_id`), plus a named column or JSON key for the exact-subgroup metadata noted for bulk exact approvals.

```mermaid
erDiagram
    scan_roots {
        TEXT drive_label PK
        TEXT root_path
        REAL updated_at
    }

    files {
        INTEGER id PK
        TEXT drive_label
        TEXT path UK
        INTEGER size_bytes
        REAL mtime
        TEXT ext
        TEXT quick_hash
        TEXT full_hash
        TEXT exif_datetime
        TEXT exif_camera
        TEXT exif_gps
        REAL media_duration
        TEXT phash
        TEXT status
        INTEGER exif_checked
    }

    app_settings {
        TEXT key PK
        TEXT value
    }

    report {
        INTEGER group_id PK
        TEXT group_key
        TEXT match_type
        INTEGER file_count
        INTEGER size_bytes
        INTEGER wasted_bytes
        INTEGER min_distance
        INTEGER max_distance
        INTEGER cross_drive
        TEXT recommended_keep
        TEXT recommended_remove
        TEXT all_paths
        TEXT keeper_reasons_json
        TEXT members_json
    }

    group_decisions {
        TEXT group_key PK
        TEXT status
        TEXT keep_path
        TEXT strategy
        REAL updated_at
    }

    quarantine_batches {
        INTEGER batch_id PK
        TEXT created_at
        TEXT quarantine_root
        INTEGER file_count
        INTEGER total_bytes
        TEXT undone_at
    }

    quarantine_moves {
        INTEGER id PK
        INTEGER batch_id FK
        TEXT group_key
        TEXT source_path
        TEXT dest_path
        INTEGER size_bytes
        TEXT status
        TEXT error
    }

    scan_roots |o..o{ files : "labels drive_label"
    files }o..o{ report : "grouped in members_json"
    app_settings }o..o{ report : "configures grouping"
    report |o..o| group_decisions : "matched by group_key not group_id"
    group_decisions |o..o{ quarantine_moves : "logged with group_key"
    quarantine_batches ||--o{ quarantine_moves : "contains batch_id"
```

- `files`: Stores one row per discovered media file with its path, size, hashes, EXIF/media metadata, pipeline status, and v2 `exif_checked` flag.
- `report`: Stores the derived duplicate groups rebuilt on each grouping run, including each group's stable `group_key`, recommended keeper, plain-English keeper reasons, and member list.
- `scan_roots`: Stores the root folder path scanned for each `drive_label` so quarantine moves stay on the same drive.
- `app_settings`: Stores user-configurable UI and matching settings (`similarity_distance`, `workers`, `near_matching_enabled`) as key-value pairs.
- `group_decisions`: Stores user review decisions (status, chosen `keep_path`, and strategy) keyed by `group_key` so approvals never drift across group renumbering.
- `quarantine_batches`: Stores one summary record per quarantine run, including its timestamp, target quarantine root, totals, and when it was undone.
- `quarantine_moves`: Stores one audit row per file moved inside a quarantine batch, recording its source path, destination path, size, status, and any error for safe undo.
