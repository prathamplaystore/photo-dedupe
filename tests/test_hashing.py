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
    return conn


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
