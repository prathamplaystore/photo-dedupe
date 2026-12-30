"""Tests for Phase 1 inventory, schema v2 migration, settings, and logging."""

from __future__ import annotations

import os
import sqlite3
import threading

import pytest

from photodedupe import db, inventory
from photodedupe.db import open_db
from photodedupe.logconfig import setup_logging


def _write(path, data: bytes = b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


@pytest.fixture
def tree(tmp_path):
    """A small drive tree with media, non-media, and nested files."""
    root = tmp_path / "driveA"
    _write(root / "a.jpg")
    _write(root / "b.JPEG")  # uppercase ext must still match
    _write(root / "sub" / "c.mp4")
    _write(root / "sub" / "deep" / "d.heic")
    _write(root / "notes.txt")  # ignored (non-media)
    _write(root / "archive.zip")  # ignored
    return root


def rows(conn):
    return {r["path"]: dict(r) for r in conn.execute("SELECT * FROM files")}


def test_scan_records_only_media(tree, tmp_path):
    conn = open_db(tmp_path / "db.sqlite")
    try:
        stats = inventory.run(conn, [("drive_a", tree)], show_progress=False)

        assert stats.seen == 4
        r = rows(conn)
        names = sorted(os.path.basename(p) for p in r)
        assert names == ["a.jpg", "b.JPEG", "c.mp4", "d.heic"]
        # non-media absent
        assert not any(p.endswith((".txt", ".zip")) for p in r)
    finally:
        conn.close()


def test_records_label_ext_size_status(tree, tmp_path):
    conn = open_db(tmp_path / "db.sqlite")
    try:
        inventory.run(conn, [("drive_a", tree)], show_progress=False)

        row = next(dict(r) for r in conn.execute("SELECT * FROM files WHERE path LIKE '%a.jpg'"))
        assert row["drive_label"] == "drive_a"
        assert row["ext"] == ".jpg"
        assert row["size_bytes"] == 1
        assert row["status"] == "scanned"
        assert row["exif_checked"] == 0
        assert row["full_hash"] is None and row["quick_hash"] is None
    finally:
        conn.close()


def test_uppercase_ext_normalized(tree, tmp_path):
    conn = open_db(tmp_path / "db.sqlite")
    try:
        inventory.run(conn, [("drive_a", tree)], show_progress=False)
        row = next(dict(r) for r in conn.execute("SELECT * FROM files WHERE path LIKE '%b.JPEG'"))
        assert row["ext"] == ".jpeg"  # lowercased
    finally:
        conn.close()


def test_scan_is_idempotent(tree, tmp_path):
    conn = open_db(tmp_path / "db.sqlite")
    try:
        inventory.run(conn, [("drive_a", tree)], show_progress=False)
        first = rows(conn)
        # rerun: no new rows, same ids
        inventory.run(conn, [("drive_a", tree)], show_progress=False)
        second = rows(conn)
        assert set(first) == set(second)
        assert {r["id"] for r in first.values()} == {r["id"] for r in second.values()}
        assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 4
    finally:
        conn.close()


def test_unchanged_file_keeps_completed_work(tree, tmp_path):
    conn = open_db(tmp_path / "db.sqlite")
    try:
        inventory.run(conn, [("drive_a", tree)], show_progress=False)
        # simulate a later phase having processed a.jpg
        conn.execute(
            "UPDATE files SET status='hashed', full_hash='deadbeef', exif_checked=1 "
            "WHERE path LIKE '%a.jpg'"
        )
        conn.commit()

        inventory.run(conn, [("drive_a", tree)], show_progress=False)
        row = next(dict(r) for r in conn.execute("SELECT * FROM files WHERE path LIKE '%a.jpg'"))
        # unchanged on disk => derived work preserved
        assert row["status"] == "hashed"
        assert row["full_hash"] == "deadbeef"
        assert row["exif_checked"] == 1
    finally:
        conn.close()


def test_changed_file_is_reflagged(tree, tmp_path):
    conn = open_db(tmp_path / "db.sqlite")
    try:
        inventory.run(conn, [("drive_a", tree)], show_progress=False)
        conn.execute(
            "UPDATE files SET status='hashed', full_hash='deadbeef', phash='abc', exif_checked=1 "
            "WHERE path LIKE '%a.jpg'"
        )
        conn.commit()

        # grow the file so size (and mtime) change
        (tree / "a.jpg").write_bytes(b"xxxxxxxxxx")
        inventory.run(conn, [("drive_a", tree)], show_progress=False)

        row = next(dict(r) for r in conn.execute("SELECT * FROM files WHERE path LIKE '%a.jpg'"))
        assert row["size_bytes"] == 10
        assert row["status"] == "scanned"  # re-flagged
        assert row["full_hash"] is None  # derived work cleared
        assert row["phash"] is None
        assert row["exif_checked"] == 0
    finally:
        conn.close()


def test_missing_drive_is_skipped(tmp_path):
    conn = open_db(tmp_path / "db.sqlite")
    try:
        stats = inventory.run(conn, [("ghost", tmp_path / "does_not_exist")], show_progress=False)
        assert stats.seen == 0
    finally:
        conn.close()


def test_multiple_drives_labelled(tree, tmp_path):
    other = tmp_path / "driveB"
    _write(other / "x.png")
    conn = open_db(tmp_path / "db.sqlite")
    try:
        stats = inventory.run(conn, [("drive_a", tree), ("drive_b", other)], show_progress=False)
        assert stats.per_drive == {"drive_a": 4, "drive_b": 1}
        labels = {r["drive_label"] for r in conn.execute("SELECT drive_label FROM files")}
        assert labels == {"drive_a", "drive_b"}
    finally:
        conn.close()


def test_skips_appledouble_system_and_quarantine_dirs(tmp_path):
    root = tmp_path / "drive"
    _write(root / "real.jpg", b"real")
    _write(root / "._IMG_001.JPG", b"appledouble")
    _write(root / "sub" / "._nested.heic", b"appledouble")
    for skip_dir in (
        ".Spotlight-V100",
        ".Trashes",
        ".fseventsd",
        "$RECYCLE.BIN",
        "System Volume Information",
        "@eaDir",
        ".AppleDouble",
        "_duplicates_review",
        "_DUPLICATES_REVIEW",
    ):
        _write(root / skip_dir / "ignored.jpg", b"skip")

    conn = open_db(tmp_path / "db.sqlite")
    try:
        stats = inventory.run(conn, [("drive_a", root)], show_progress=False)
        assert stats.seen == 1
        found = [os.path.basename(r["path"]) for r in conn.execute("SELECT path FROM files")]
        assert found == ["real.jpg"]

        saved_root = conn.execute(
            "SELECT root_path FROM scan_roots WHERE drive_label = 'drive_a'"
        ).fetchone()
        assert saved_root is not None
        assert saved_root["root_path"] == os.path.abspath(str(root))
    finally:
        conn.close()


def test_skips_windows_junction_or_symlink(tmp_path):
    """Directory junctions (Windows) / symlinks must not be traversed or double-counted."""
    import subprocess
    import sys

    root = tmp_path / "drive"
    target = tmp_path / "outside"
    _write(root / "real.jpg", b"1")
    _write(target / "linked.jpg", b"2")
    link_path = root / "linked_dir"

    if sys.platform == "win32":
        res = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target)],
            capture_output=True,
            check=False,
        )
        if res.returncode != 0:
            pytest.skip("could not create Windows directory junction")
    else:
        os.symlink(target, link_path, target_is_directory=True)

    conn = open_db(tmp_path / "db.sqlite")
    try:
        stats = inventory.run(conn, [("drive_a", root)], show_progress=False)
        assert stats.seen == 1
        found = [os.path.basename(r["path"]) for r in conn.execute("SELECT path FROM files")]
        assert found == ["real.jpg"]
    finally:
        conn.close()


def test_prunes_missing_files_only_on_clean_completed_scan(tmp_path):
    root = tmp_path / "drive"
    keep_file = _write(root / "keep.jpg", b"1")
    gone_file = _write(root / "gone.jpg", b"2")

    conn = open_db(tmp_path / "db.sqlite")
    try:
        inventory.run(conn, [("drive_a", root)], show_progress=False)
        assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 2

        gone_file.unlink()

        # Cancelled scan must NOT prune missing rows.
        cancel = threading.Event()
        cancel.set()
        stats_cancelled = inventory.run(
            conn, [("drive_a", root)], show_progress=False, cancel_event=cancel
        )
        assert stats_cancelled.cancelled is True
        assert stats_cancelled.pruned == 0
        assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 2

        # Clean completed scan prunes the missing row.
        stats_clean = inventory.run(conn, [("drive_a", root)], show_progress=False)
        assert stats_clean.pruned == 1
        remaining = [r["path"] for r in conn.execute("SELECT path FROM files")]
        assert remaining == [os.path.abspath(str(keep_file))]
    finally:
        conn.close()


def test_v1_database_auto_migrates_to_v2_idempotently(tmp_path):
    db_path = tmp_path / "legacy_v1.sqlite"
    raw = sqlite3.connect(str(db_path))
    try:
        raw.executescript(
            """
            CREATE TABLE files (
              id INTEGER PRIMARY KEY,
              drive_label TEXT,
              path TEXT UNIQUE,
              size_bytes INTEGER,
              mtime REAL,
              ext TEXT,
              quick_hash TEXT,
              full_hash TEXT,
              exif_datetime TEXT,
              exif_camera TEXT,
              exif_gps TEXT,
              media_duration REAL,
              phash TEXT,
              status TEXT DEFAULT 'scanned'
            );
            CREATE TABLE report (
              group_id INTEGER PRIMARY KEY,
              match_type TEXT,
              file_count INTEGER,
              size_bytes INTEGER,
              wasted_bytes INTEGER,
              min_distance INTEGER,
              max_distance INTEGER,
              cross_drive INTEGER,
              recommended_keep TEXT,
              recommended_remove TEXT,
              all_paths TEXT
            );
            INSERT INTO files (drive_label, path, size_bytes, mtime, ext, full_hash, phash, status)
            VALUES
              ('drive_a', '/p/a.jpg', 100, 1.0, '.jpg', 'aaa', 'ffffffff00000000', 'phash_done'),
              ('drive_a', '/p/b.jpg', 200, 2.0, '.jpg', 'bbb', NULL, 'exif_done'),
              ('drive_a', '/p/c.jpg', 300, 3.0, '.jpg', 'ccc', NULL, 'hashed');
            INSERT INTO report (group_id, match_type, file_count) VALUES (1, 'exact', 2);
            PRAGMA user_version = 1;
            """
        )
        raw.commit()
    finally:
        raw.close()

    conn = open_db(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 15000

        by_path = {r["path"]: dict(r) for r in conn.execute("SELECT * FROM files")}
        # Old v1 phash cleared and status stepped back to exif_done; exif_checked backfilled.
        assert by_path["/p/a.jpg"]["phash"] is None
        assert by_path["/p/a.jpg"]["status"] == "exif_done"
        assert by_path["/p/a.jpg"]["exif_checked"] == 1
        assert by_path["/p/b.jpg"]["exif_checked"] == 1
        assert by_path["/p/c.jpg"]["exif_checked"] == 0
        assert by_path["/p/a.jpg"]["full_hash"] == "aaa"

        report_cols = {r["name"] for r in conn.execute("PRAGMA table_info(report)")}
        assert {"group_key", "keeper_reasons_json", "members_json"}.issubset(report_cols)

        tables = {
            r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {
            "scan_roots",
            "app_settings",
            "group_decisions",
            "quarantine_batches",
            "quarantine_moves",
        }.issubset(tables)

        # Write a new v2 phash, reopen DB, verify idempotent migration does NOT wipe it.
        conn.execute(
            "UPDATE files SET phash = '1234567890abcdef', status = 'phash_done' "
            "WHERE path = '/p/a.jpg'"
        )
        conn.commit()
    finally:
        conn.close()

    conn2 = open_db(db_path)
    try:
        row = conn2.execute("SELECT phash, status FROM files WHERE path = '/p/a.jpg'").fetchone()
        assert row["phash"] == "1234567890abcdef"
        assert row["status"] == "phash_done"
    finally:
        conn2.close()


def test_settings_defaults_and_roundtrip(tmp_path):
    conn = open_db(tmp_path / "settings.sqlite")
    try:
        assert db.get_settings(conn) == {
            "similarity_distance": 7,
            "workers": 8,
            "near_matching_enabled": True,
        }
        updated = db.set_settings(
            conn, {"similarity_distance": 10, "workers": 4, "near_matching_enabled": False}
        )
        assert updated == {
            "similarity_distance": 10,
            "workers": 4,
            "near_matching_enabled": False,
        }
        assert db.get_settings(conn) == updated
    finally:
        conn.close()


def test_setup_logging_closes_prior_file_handles(tmp_path):
    log1 = setup_logging(tmp_path / "one.sqlite")
    log2 = setup_logging(tmp_path / "two.sqlite")
    # Closing the first handler allows deleting log1 even on Windows.
    log1.unlink()
    assert not log1.exists()
    assert log2.exists()
    # Close final handler cleanly.
    import logging

    logger = logging.getLogger("photodedupe")
    for h in list(logger.handlers):
        h.close()
    logger.handlers.clear()
