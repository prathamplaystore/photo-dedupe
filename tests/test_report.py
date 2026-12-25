"""Tests for Phase 5+6: combining exact and near groups into one consistent report."""

from __future__ import annotations

import os
import shutil

import pytest

from photodedupe import hashphase, inventory, phashphase, reportphase
from photodedupe.db import open_db
from tests.test_phash import _gradient, _recompress, _save_jpeg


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
    return conn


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
    rows = reportphase.build_report(overlap_db)
    by_type = {r["match_type"]: r for r in rows}
    assert sorted(r["match_type"] for r in rows) == ["exact", "near"]

    exact = by_type["exact"]
    assert exact["file_count"] == 3

    near = by_type["near"]
    assert near["file_count"] == 2
    assert {_name(p) for p in near["all_paths"]} == {
        _name(exact["recommended_keep"]),
        "IMG-WA0001.jpg",
    }
    assert [_name(p) for p in near["recommended_remove"]] == ["IMG-WA0001.jpg"]
    assert near["wasted_bytes"] == os.path.getsize(near["recommended_remove"][0])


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
    inventory.run(conn, [("drive_a", drive_a), ("drive_b", drive_b)], show_progress=False)
    hashphase.run(conn, show_progress=False)
    metadataphase.run(conn, show_progress=False)
    phashphase.run(conn, show_progress=False)

    rows = reportphase.build_report(conn)
    assert len(rows) == 1
    row = rows[0]
    assert row["match_type"] == "near"
    assert _name(row["recommended_keep"]) == "original.jpg"
    assert sorted(_name(p) for p in row["recommended_remove"]) == ["small (1).jpg", "small.jpg"]
    assert row["file_count"] == 3
    assert row["wasted_bytes"] == sum(os.path.getsize(p) for p in row["recommended_remove"])


def test_report_keeper_is_deterministic(overlap_db):
    first = reportphase.build_report(overlap_db)
    second = reportphase.build_report(overlap_db)
    assert [r["recommended_keep"] for r in first] == [r["recommended_keep"] for r in second]
