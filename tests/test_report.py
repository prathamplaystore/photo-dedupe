"""Tests for Phase 5+6: combining exact and near groups into one consistent report."""

from __future__ import annotations

import csv
import json
import os
import shutil

import pytest

from photodedupe import db, hashphase, inventory, phashphase, reportphase
from photodedupe.db import open_db
from tests.test_phash import _gradient, _recompress, _save_jpeg

_BANNED_JARGON = ("exif", "sha-256", "phash", "hamming", "sqlite")


@pytest.fixture
def overlap_db(tmp_path):
    """Three byte-identical copies (exact group) plus one recompressed copy (near match)."""
    drive_a = tmp_path / "driveA"
    drive_b = tmp_path / "driveB"
    img = _gradient()
    _save_jpeg(drive_a / "photo.jpg", img, quality=95)
    (drive_b / "Backup").mkdir(parents=True)
    shutil.copy2(drive_a / "photo.jpg", drive_b / "Backup" / "photo copy.jpg")
    shutil.copy2(drive_a / "photo.jpg", drive_b / "Backup" / "holiday.jpg")
    _save_jpeg(drive_b / "WhatsApp" / "IMG-WA0001.jpg", _recompress(img, quality=50), quality=50)

    conn = open_db(tmp_path / "db.sqlite")
    inventory.run(conn, [("drive_a", drive_a), ("drive_b", drive_b)], show_progress=False)
    hashphase.run(conn, show_progress=False)
    phashphase.run(conn, show_progress=False)
    try:
        yield conn
    finally:
        conn.close()


def _name(path):
    return os.path.basename(path)


def test_report_never_removes_a_file_another_row_keeps(overlap_db):
    rows = reportphase.build_report(overlap_db)
    kept = {r["recommended_keep"] for r in rows}
    removed = {p for r in rows for p in r["recommended_remove"]}
    assert not kept & removed
    all_files = {p for r in rows for p in r["all_paths"]}
    assert all_files - removed  # something always survives


def test_report_lists_exact_copies_once_and_near_copy_against_the_keeper(overlap_db):
    """Every file must appear in strictly ONE report row (even when exact keeper wins near row)."""
    rows = reportphase.build_report(overlap_db)
    assert len(rows) == 1
    row = rows[0]
    assert row["match_type"] == "near"
    assert row["file_count"] == 4

    # Hard rule: no file path appears in more than one report row.
    all_seen = [p for r in rows for p in r["all_paths"]]
    assert len(all_seen) == len(set(all_seen))

    # The two absorbed byte-identical copies are tagged is_exact_remove=True;
    # the recompressed WhatsApp copy is tagged is_exact_remove=False.
    members = row["members"]
    exact_sub = [m for m in members if m["is_exact_remove"]]
    assert len(exact_sub) == 2
    assert {_name(p) for p in row["all_paths"]} == {
        "photo.jpg",
        "photo copy.jpg",
        "holiday.jpg",
        "IMG-WA0001.jpg",
    }
    assert "IMG-WA0001.jpg" in {_name(p) for p in row["recommended_remove"]}
    expected_wasted = sum(os.path.getsize(p) for p in row["recommended_remove"])
    assert row["wasted_bytes"] == expected_wasted


def test_exact_set_beaten_by_better_version_folds_into_one_near_row(tmp_path):
    """Two identical low-quality copies + a better original: one row, original kept, both copies removed."""
    from PIL import Image

    from photodedupe import metadataphase

    drive_a = tmp_path / "driveA"
    drive_b = tmp_path / "driveB"
    img = _gradient(256)
    exif = Image.Exif()
    exif[0x0110] = "TestCam"
    (drive_a / "Trip").mkdir(parents=True)
    img.save(drive_a / "Trip" / "original.jpg", "JPEG", quality=95, exif=exif)
    _save_jpeg(drive_b / "WhatsApp" / "small.jpg", _recompress(img, quality=40), quality=40)
    shutil.copy2(drive_b / "WhatsApp" / "small.jpg", drive_b / "WhatsApp" / "small (1).jpg")

    conn = open_db(tmp_path / "db.sqlite")
    try:
        inventory.run(conn, [("drive_a", drive_a), ("drive_b", drive_b)], show_progress=False)
        hashphase.run(conn, show_progress=False)
        metadataphase.run(conn, show_progress=False)
        phashphase.run(conn, show_progress=False)

        rows = reportphase.build_report(conn)
        assert len(rows) == 1
        row = rows[0]
        assert row["match_type"] == "near"
        assert _name(row["recommended_keep"]) == "original.jpg"
        assert sorted(_name(p) for p in row["recommended_remove"]) == [
            "small (1).jpg",
            "small.jpg",
        ]
        assert row["file_count"] == 3
        assert row["wasted_bytes"] == sum(os.path.getsize(p) for p in row["recommended_remove"])
        # One exact duplicate copy was absorbed into the near row.
        assert len(row["exact_remove_paths"]) == 1
    finally:
        conn.close()


def test_report_keeper_is_deterministic(overlap_db):
    first = reportphase.build_report(overlap_db)
    second = reportphase.build_report(overlap_db)
    assert [r["recommended_keep"] for r in first] == [r["recommended_keep"] for r in second]
    assert [r["group_key"] for r in first] == [r["group_key"] for r in second]


def test_keep_smaller_picks_whatsapp_over_original_but_rejects_thumbnails(tmp_path):
    conn = open_db(tmp_path / "smaller.sqlite")
    try:
        conn.executemany(
            "INSERT INTO files (drive_label, path, size_bytes, mtime, ext, "
            "exif_datetime, phash, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "drive_a",
                    "/photos/Trip/original.jpg",
                    4_000_000,
                    100.0,
                    ".jpg",
                    "2024:05:01 10:00:00",
                    "0000000000000000",
                    "phash_done",
                ),
                (
                    "drive_b",
                    "/photos/WhatsApp Images/IMG-WA001.jpg",
                    180_000,
                    200.0,
                    ".jpg",
                    None,
                    "0000000000000003",
                    "phash_done",
                ),
                (
                    "drive_b",
                    "/photos/.thumbnails/tiny.jpg",
                    4_000,
                    200.0,
                    ".jpg",
                    None,
                    "0000000000000001",
                    "phash_done",
                ),
            ],
        )
        conn.commit()

        orig_rows = reportphase.build_report(conn, strategy="keep_original")
        assert len(orig_rows) == 1
        assert orig_rows[0]["recommended_keep"] == "/photos/Trip/original.jpg"
        assert "Has camera date" in orig_rows[0]["keeper_reasons"]

        small_rows = reportphase.build_report(conn, strategy="keep_smaller")
        assert len(small_rows) == 1
        assert small_rows[0]["recommended_keep"] == "/photos/WhatsApp Images/IMG-WA001.jpg"
        assert "/photos/.thumbnails/tiny.jpg" in small_rows[0]["recommended_remove"]
        assert "/photos/Trip/original.jpg" in small_rows[0]["recommended_remove"]
        assert "Smaller copy to save space" in small_rows[0]["keeper_reasons"]

        # Verify plain-English keeper_reasons and cues have zero banned jargon.
        for row in orig_rows + small_rows:
            texts = list(row["keeper_reasons"]) + [cue for m in row["members"] for cue in m["cues"]]
            for t in texts:
                low = t.lower()
                for jargon in _BANNED_JARGON:
                    assert jargon not in low, f"jargon {jargon!r} found in {t!r}"
    finally:
        conn.close()


def test_group_key_stability_and_invalidation():
    k1 = reportphase.compute_group_key(["/b.jpg", "/a.jpg"])
    k2 = reportphase.compute_group_key(["/a.jpg", "/b.jpg"])
    k3 = reportphase.compute_group_key(["/a.jpg", "/b.jpg", "/c.jpg"])
    assert k1 == k2
    assert k1 != k3


def test_pipe_paths_and_save_to_db_and_csv(tmp_path):
    conn = open_db(tmp_path / "pipe_report.sqlite")
    try:
        p1 = "/Volumes/A/Trip | 1/img|a.jpg"
        p2 = "/Volumes/B/Trip | 2/img|b.jpg"
        conn.executemany(
            "INSERT INTO files (drive_label, path, size_bytes, mtime, ext, "
            "quick_hash, full_hash, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("drive_a", p1, 2048, 10.0, ".jpg", "q", "f", "hashed"),
                ("drive_b", p2, 2048, 20.0, ".jpg", "q", "f", "hashed"),
            ],
        )
        conn.commit()

        rows = reportphase.build_report(conn)
        assert len(rows) == 1
        assert set(rows[0]["all_paths"]) == {p1, p2}

        reportphase.save_to_db(conn, rows)
        db_row = conn.execute("SELECT * FROM report").fetchone()
        assert db_row["group_key"] == rows[0]["group_key"]
        members = json.loads(db_row["members_json"])
        assert {m["path"] for m in members} == {p1, p2}
        reasons = json.loads(db_row["keeper_reasons_json"])
        assert len(reasons) >= 1

        csv_path = tmp_path / "report.csv"
        reportphase.write_csv(rows, str(csv_path))
        with open(csv_path, encoding="utf-8", newline="") as fh:
            header = next(csv.reader(fh))
        assert header == [
            "group_id",
            "match_type",
            "file_count",
            "size_bytes",
            "wasted_bytes",
            "min_distance",
            "max_distance",
            "cross_drive",
            "recommended_keep",
            "recommended_remove",
            "all_paths",
        ]
    finally:
        conn.close()


def test_build_report_respects_near_matching_disabled_setting(overlap_db):
    db.set_settings(overlap_db, {"near_matching_enabled": False})
    rows = reportphase.build_report(overlap_db)
    assert all(r["match_type"] == "exact" for r in rows)
    assert len(rows) == 1
