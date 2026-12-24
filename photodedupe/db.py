"""SQLite is the single source of truth for the whole pipeline.

Every phase reads and writes the ``files`` table rather than holding 50k+ rows
in memory (spec: "source of truth, not in-memory structures"). Connections are
opened with pragmas tuned for a long, batched, single-writer workload.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

# Schema matches dedupe_spec.md exactly. ``status`` drives resumability:
# scanned -> hashed -> exif_done -> phash_done.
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
  media_duration REAL,              -- for video
  phash TEXT,                       -- perceptual hash, images only
  status TEXT DEFAULT 'scanned'     -- scanned -> hashed -> exif_done -> phash_done
);
CREATE INDEX IF NOT EXISTS idx_size ON files(size_bytes);
CREATE INDEX IF NOT EXISTS idx_quickhash ON files(quick_hash);
CREATE INDEX IF NOT EXISTS idx_fullhash ON files(full_hash);
CREATE INDEX IF NOT EXISTS idx_status ON files(status);
"""

# Bump when SCHEMA_SQL changes in a way that needs a migration.
SCHEMA_VERSION = 1


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open (creating if needed) the dedupe database with tuned pragmas."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    # WAL: readers don't block the single writer, and it survives crashes far
    # better than the default rollback journal for a multi-hour scan.
    conn.execute("PRAGMA journal_mode = WAL")
    # NORMAL is safe under WAL and much faster than FULL for batched commits.
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA temp_store = MEMORY")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    """Create the schema if absent. Idempotent; safe to call every run."""
    conn.executescript(SCHEMA_SQL)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()


def open_db(db_path: str | Path) -> sqlite3.Connection:
    """Convenience: connect + init_db in one call."""
    conn = connect(db_path)
    init_db(conn)
    return conn
