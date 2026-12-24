"""Tests for Phase 1 inventory."""

from __future__ import annotations

import os

import pytest

from photodedupe import inventory
from photodedupe.db import open_db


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
    stats = inventory.run(conn, [("drive_a", tree)], show_progress=False)

    assert stats.seen == 4
    r = rows(conn)
    names = sorted(os.path.basename(p) for p in r)
    assert names == ["a.jpg", "b.JPEG", "c.mp4", "d.heic"]
    # non-media absent
    assert not any(p.endswith((".txt", ".zip")) for p in r)


def test_records_label_ext_size_status(tree, tmp_path):
    conn = open_db(tmp_path / "db.sqlite")
    inventory.run(conn, [("drive_a", tree)], show_progress=False)

    row = next(
        dict(r)
        for r in conn.execute("SELECT * FROM files WHERE path LIKE '%a.jpg'")
    )
    assert row["drive_label"] == "drive_a"
    assert row["ext"] == ".jpg"
    assert row["size_bytes"] == 1
    assert row["status"] == "scanned"
    assert row["full_hash"] is None and row["quick_hash"] is None


def test_uppercase_ext_normalized(tree, tmp_path):
    conn = open_db(tmp_path / "db.sqlite")
    inventory.run(conn, [("drive_a", tree)], show_progress=False)
    row = next(
        dict(r) for r in conn.execute("SELECT * FROM files WHERE path LIKE '%b.JPEG'")
    )
    assert row["ext"] == ".jpeg"  # lowercased


def test_scan_is_idempotent(tree, tmp_path):
    conn = open_db(tmp_path / "db.sqlite")
    inventory.run(conn, [("drive_a", tree)], show_progress=False)
    first = rows(conn)
    # rerun: no new rows, same ids
    inventory.run(conn, [("drive_a", tree)], show_progress=False)
    second = rows(conn)
    assert set(first) == set(second)
    assert {r["id"] for r in first.values()} == {r["id"] for r in second.values()}
    assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 4


def test_unchanged_file_keeps_completed_work(tree, tmp_path):
    conn = open_db(tmp_path / "db.sqlite")
    inventory.run(conn, [("drive_a", tree)], show_progress=False)
    # simulate a later phase having processed a.jpg
    conn.execute(
        "UPDATE files SET status='hashed', full_hash='deadbeef' WHERE path LIKE '%a.jpg'"
    )
    conn.commit()

    inventory.run(conn, [("drive_a", tree)], show_progress=False)
    row = next(
        dict(r) for r in conn.execute("SELECT * FROM files WHERE path LIKE '%a.jpg'")
    )
    # unchanged on disk => derived work preserved
    assert row["status"] == "hashed"
    assert row["full_hash"] == "deadbeef"


def test_changed_file_is_reflagged(tree, tmp_path):
    conn = open_db(tmp_path / "db.sqlite")
    inventory.run(conn, [("drive_a", tree)], show_progress=False)
    conn.execute(
        "UPDATE files SET status='hashed', full_hash='deadbeef', phash='abc' "
        "WHERE path LIKE '%a.jpg'"
    )
    conn.commit()

    # grow the file so size (and mtime) change
    (tree / "a.jpg").write_bytes(b"xxxxxxxxxx")
    inventory.run(conn, [("drive_a", tree)], show_progress=False)

    row = next(
        dict(r) for r in conn.execute("SELECT * FROM files WHERE path LIKE '%a.jpg'")
    )
    assert row["size_bytes"] == 10
    assert row["status"] == "scanned"  # re-flagged
    assert row["full_hash"] is None  # derived work cleared
    assert row["phash"] is None


def test_missing_drive_is_skipped(tmp_path):
    conn = open_db(tmp_path / "db.sqlite")
    stats = inventory.run(
        conn, [("ghost", tmp_path / "does_not_exist")], show_progress=False
    )
    assert stats.seen == 0


def test_multiple_drives_labelled(tree, tmp_path):
    other = tmp_path / "driveB"
    _write(other / "x.png")
    conn = open_db(tmp_path / "db.sqlite")
    stats = inventory.run(
        conn, [("drive_a", tree), ("drive_b", other)], show_progress=False
    )
    assert stats.per_drive == {"drive_a": 4, "drive_b": 1}
    labels = {r["drive_label"] for r in conn.execute("SELECT drive_label FROM files")}
    assert labels == {"drive_a", "drive_b"}
