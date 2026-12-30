"""Tests for Phase 2 hashing and exact-duplicate detection."""

from __future__ import annotations

import hashlib

import pytest

from photodedupe import hashphase, inventory
from photodedupe.db import open_db
from photodedupe.hashing import QUICK_BYTES, full_hash, quick_hash


def _write(path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


# --- primitives ---------------------------------------------------------------


def test_quick_hash_identical_and_different(tmp_path):
    a = _write(tmp_path / "a.jpg", b"hello world")
    b = _write(tmp_path / "b.jpg", b"hello world")
    c = _write(tmp_path / "c.jpg", b"different!!")
    assert quick_hash(a) == quick_hash(b)
    assert quick_hash(a) != quick_hash(c)


def test_quick_hash_reads_tail(tmp_path):
    # Two files identical except the final byte, larger than the head window,
    # must differ — proving the tail is hashed, not just the head.
    head = b"H" * QUICK_BYTES
    a = _write(tmp_path / "a.jpg", head + b"M" * 1000 + b"X")
    b = _write(tmp_path / "b.jpg", head + b"M" * 1000 + b"Y")
    assert quick_hash(a) != quick_hash(b)


def test_full_hash_matches_hashlib(tmp_path):
    data = b"\x00\x01\x02" * 100_000
    p = _write(tmp_path / "v.mp4", data)
    assert full_hash(p) == hashlib.sha256(data).hexdigest()


# --- pipeline -----------------------------------------------------------------


@pytest.fixture
def dupe_db(tmp_path):
    """Two 'drives' with a known set of exact and non-duplicate files."""
    a = tmp_path / "driveA"
    b = tmp_path / "driveB"
    # exact byte-identical pair across drives
    _write(a / "photo.jpg", b"same-bytes-content")
    _write(b / "photo_copy.jpg", b"same-bytes-content")
    # unique file, shares size with nothing
    _write(a / "unique.png", b"totally unique bytes here")
    # quick-hash collision but NOT byte-identical: same size, same first+last
    # 64KB, different middle -> should survive quick filter, fail full hash.
    head = b"H" * QUICK_BYTES
    tail = b"T" * QUICK_BYTES
    _write(a / "big1.mp4", head + b"AAAA" + tail)
    _write(b / "big2.mp4", head + b"BBBB" + tail)

    conn = open_db(tmp_path / "db.sqlite")
    inventory.run(conn, [("drive_a", a), ("drive_b", b)], show_progress=False)
    try:
        yield conn
    finally:
        conn.close()


def test_quick_only_leaves_status_scanned(dupe_db):
    hashphase.run(dupe_db, quick_only=True, show_progress=False)
    rows = dupe_db.execute("SELECT quick_hash, full_hash, status FROM files").fetchall()
    assert all(r["quick_hash"] is not None for r in rows)  # all quick-hashed
    assert all(r["full_hash"] is None for r in rows)  # no full hashing
    assert all(r["status"] == "scanned" for r in rows)  # not advanced


def test_quick_only_finds_candidate_groups(dupe_db):
    hashphase.run(dupe_db, quick_only=True, show_progress=False)
    groups = hashphase.duplicate_groups(dupe_db, exact=False)
    # Two candidate groups: the exact pair, and the big1/big2 quick-collision.
    assert len(groups) == 2
    assert all(g["cross_drive"] for g in groups)
    assert all(g["match_type"] == "quick" for g in groups)


def test_full_pass_distinguishes_true_duplicates(dupe_db):
    stats = hashphase.run(dupe_db, quick_only=False, show_progress=False)
    # 4 collision candidates get full-hashed (the exact pair + the big pair);
    # the unique.png is never a candidate.
    assert stats.full_hashed == 4

    exact = hashphase.duplicate_groups(dupe_db, exact=True)
    # Only the truly byte-identical pair remains an exact duplicate.
    assert len(exact) == 1
    g = exact[0]
    assert g["count"] == 2
    assert {p.split("\\")[-1].split("/")[-1] for p in g["paths"]} == {
        "photo.jpg",
        "photo_copy.jpg",
    }


def test_all_files_advance_to_hashed(dupe_db):
    hashphase.run(dupe_db, quick_only=False, show_progress=False)
    statuses = {r["status"] for r in dupe_db.execute("SELECT status FROM files")}
    assert statuses == {"hashed"}


def test_hash_is_resumable(dupe_db):
    # First a quick-only run, then a full run should complete the rest without
    # re-quick-hashing (quick_hash already set) and produce the exact group.
    hashphase.run(dupe_db, quick_only=True, show_progress=False)
    stats2 = hashphase.run(dupe_db, quick_only=False, show_progress=False)
    assert stats2.quick_hashed == 0  # nothing left to quick-hash
    assert stats2.full_hashed == 4
    assert len(hashphase.duplicate_groups(dupe_db, exact=True)) == 1


def test_duplicate_groups_preserves_pipe_in_paths(tmp_path):
    """Filenames containing '|' (valid on macOS/Linux) must never split or corrupt."""
    conn = open_db(tmp_path / "pipe.sqlite")
    try:
        p1 = "/Volumes/DriveA/Trips | 2024/beach|01.jpg"
        p2 = "/Volumes/DriveB/Backup | 2024/beach|02.jpg"
        conn.executemany(
            "INSERT INTO files (drive_label, path, size_bytes, mtime, ext, "
            "quick_hash, full_hash, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("drive_a", p1, 5000, 100.0, ".jpg", "qh1", "fh1", "hashed"),
                ("drive_b", p2, 5000, 200.0, ".jpg", "qh1", "fh1", "hashed"),
            ],
        )
        conn.commit()

        exact = hashphase.duplicate_groups(conn, exact=True)
        assert len(exact) == 1
        assert exact[0]["count"] == 2
        assert exact[0]["paths"] == [p1, p2]
        assert exact[0]["cross_drive"] is True

        quick = hashphase.duplicate_groups(conn, exact=False)
        assert len(quick) == 1
        assert quick[0]["paths"] == [p1, p2]
    finally:
        conn.close()


def test_cancelled_hash_does_not_promote_status(dupe_db):
    import threading

    cancel = threading.Event()
    cancel.set()
    stats = hashphase.run(dupe_db, show_progress=False, cancel_event=cancel)
    assert stats.cancelled is True
    statuses = {r["status"] for r in dupe_db.execute("SELECT status FROM files")}
    assert statuses == {"scanned"}
