"""SQLite is the single source of truth for the whole pipeline.

Every phase reads and writes the ``files`` table rather than holding 50k+ rows
in memory (spec: "source of truth, not in-memory structures"). Connections are
opened with pragmas tuned for a long, batched, single-writer workload.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

# Schema matches dedupe_spec.md plus v2 web-UI / quarantine / settings tables.
# ``status`` drives resumability: scanned -> hashed -> exif_done -> phash_done.
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS files (
  id INTEGER PRIMARY KEY,
  drive_label TEXT,                 -- 'drive_a' / 'drive_b', user-chosen
  path TEXT UNIQUE,
  size_bytes INTEGER,
  mtime REAL,
  ext TEXT,
  quick_hash TEXT,                  -- hash of first+last 64KB, fast prefilter
  full_hash TEXT,                   -- SHA-256 of whole file, computed lazily
  exif_datetime TEXT,               -- capture date from EXIF, if present
  exif_camera TEXT,
  exif_gps TEXT,
  exif_checked INTEGER DEFAULT 0,   -- 1 once metadata pass successfully inspected file
  media_duration REAL,              -- for video
  phash TEXT,                       -- perceptual hash, images only
  status TEXT DEFAULT 'scanned'     -- scanned -> hashed -> exif_done -> phash_done
);
CREATE INDEX IF NOT EXISTS idx_size ON files(size_bytes);
CREATE INDEX IF NOT EXISTS idx_quickhash ON files(quick_hash);
CREATE INDEX IF NOT EXISTS idx_fullhash ON files(full_hash);
CREATE INDEX IF NOT EXISTS idx_status ON files(status);

CREATE TABLE IF NOT EXISTS report (
  group_id INTEGER PRIMARY KEY,
  group_key TEXT,
  match_type TEXT,
  file_count INTEGER,
  size_bytes INTEGER,
  wasted_bytes INTEGER,
  min_distance INTEGER,
  max_distance INTEGER,
  cross_drive INTEGER,
  recommended_keep TEXT,
  recommended_remove TEXT,
  all_paths TEXT,
  keeper_reasons_json TEXT,
  members_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_report_group_key ON report(group_key);

CREATE TABLE IF NOT EXISTS scan_roots (
  drive_label TEXT PRIMARY KEY,
  root_path TEXT NOT NULL,
  updated_at REAL
);

CREATE TABLE IF NOT EXISTS app_settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS group_decisions (
  group_key TEXT PRIMARY KEY,
  status TEXT NOT NULL,
  keep_path TEXT,
  strategy TEXT,
  updated_at REAL
);

CREATE TABLE IF NOT EXISTS quarantine_batches (
  batch_id INTEGER PRIMARY KEY,
  created_at TEXT NOT NULL,
  quarantine_root TEXT NOT NULL,
  file_count INTEGER,
  total_bytes INTEGER,
  undone_at TEXT
);

CREATE TABLE IF NOT EXISTS quarantine_moves (
  id INTEGER PRIMARY KEY,
  batch_id INTEGER NOT NULL,
  group_key TEXT,
  source_path TEXT NOT NULL,
  dest_path TEXT NOT NULL,
  size_bytes INTEGER,
  status TEXT NOT NULL,
  error TEXT,
  FOREIGN KEY (batch_id) REFERENCES quarantine_batches(batch_id)
);
CREATE INDEX IF NOT EXISTS idx_quarantine_moves_batch_id ON quarantine_moves(batch_id);
"""

# Bump when SCHEMA_SQL changes in a way that needs a migration.
SCHEMA_VERSION = 2

DEFAULT_SETTINGS: dict[str, int | bool] = {
    "similarity_distance": 7,
    "workers": 8,
    "near_matching_enabled": True,
}


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _parse_bool(val: object) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    raise ValueError(f"invalid boolean setting value: {val!r}")


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open (creating if needed) the dedupe database with tuned pragmas."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 15000")
    # WAL: readers don't block the single writer, and it survives crashes far
    # better than the default rollback journal for a multi-hour scan.
    conn.execute("PRAGMA journal_mode = WAL")
    # NORMAL is safe under WAL and much faster than FULL for batched commits.
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA temp_store = MEMORY")
    return conn


def _migrate_v1_to_v2(conn: sqlite3.Connection, user_version: int) -> None:
    """Upgrade an existing v1 database in-place to schema v2."""
    files_cols = _table_columns(conn, "files")
    if "exif_checked" not in files_cols:
        conn.execute("ALTER TABLE files ADD COLUMN exif_checked INTEGER DEFAULT 0")
        conn.execute(
            "UPDATE files SET exif_checked = 1 WHERE status IN ('exif_done', 'phash_done')"
        )

    if user_version < 2:
        # Clear old non-EXIF-transposed v1 pHashes so rotated portraits re-hash cleanly.
        conn.execute(
            "UPDATE files SET phash = NULL, status = 'exif_done' "
            "WHERE phash IS NOT NULL AND status = 'phash_done'"
        )
        conn.execute("UPDATE files SET phash = NULL WHERE phash IS NOT NULL")

    if _table_exists(conn, "report"):
        report_cols = _table_columns(conn, "report")
        if not {"group_key", "keeper_reasons_json", "members_json"}.issubset(report_cols):
            conn.execute("DROP TABLE report")

    conn.commit()


def init_db(conn: sqlite3.Connection) -> None:
    """Create or migrate the schema to v2. Idempotent; safe to call every run."""
    user_version = conn.execute("PRAGMA user_version").fetchone()[0]
    if _table_exists(conn, "files"):
        files_cols = _table_columns(conn, "files")
        if user_version < SCHEMA_VERSION or "exif_checked" not in files_cols:
            _migrate_v1_to_v2(conn, user_version)

    conn.executescript(SCHEMA_SQL)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()


def open_db(db_path: str | Path) -> sqlite3.Connection:
    """Convenience: connect + init_db in one call."""
    conn = connect(db_path)
    init_db(conn)
    return conn


def get_settings(conn: sqlite3.Connection) -> dict:
    """Read application settings from ``app_settings`` overlaid onto defaults."""
    settings: dict[str, int | bool] = dict(DEFAULT_SETTINGS)
    if not _table_exists(conn, "app_settings"):
        return settings

    rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
    for r in rows:
        key, raw = r["key"], r["value"]
        if key == "similarity_distance":
            try:
                settings[key] = int(raw)
            except (TypeError, ValueError):
                pass
        elif key == "workers":
            try:
                settings[key] = max(1, int(raw))
            except (TypeError, ValueError):
                pass
        elif key == "near_matching_enabled":
            try:
                settings[key] = _parse_bool(raw)
            except ValueError:
                pass
    return settings


def set_settings(conn: sqlite3.Connection, updates: dict) -> dict:
    """Persist known setting keys into ``app_settings`` and return updated settings."""
    to_write: list[tuple[str, str]] = []
    for key, val in updates.items():
        if key == "similarity_distance":
            iv = int(val)
            if not 0 <= iv <= 64:
                raise ValueError(f"similarity_distance out of range: {iv}")
            to_write.append((key, str(iv)))
        elif key == "workers":
            iv = int(val)
            if iv < 1:
                raise ValueError(f"workers must be >= 1: {iv}")
            to_write.append((key, str(iv)))
        elif key == "near_matching_enabled":
            bv = _parse_bool(val)
            to_write.append((key, "true" if bv else "false"))

    if to_write:
        with conn:
            conn.executemany(
                "INSERT INTO app_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                to_write,
            )
    return get_settings(conn)
