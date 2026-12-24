"""Tests for Phase 3 metadata extraction."""

from __future__ import annotations

import shutil

import pytest
from PIL import ExifTags, Image

from photodedupe import inventory, metadataphase
from photodedupe.db import open_db
from photodedupe.exif_extract import extract_image_metadata, extract_video_metadata


def _make_jpeg(path, *, with_exif: bool):
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (8, 8), color="red")
    if not with_exif:
        img.save(path)
        return
    exif = Image.Exif()
    exif[271] = "TestCam"  # Make
    exif[272] = "X100"  # Model
    exif.get_ifd(ExifTags.IFD.Exif)[36867] = "2022:05:07 01:27:41"  # DateTimeOriginal
    img.save(path, exif=exif)


# --- primitives ---------------------------------------------------------------


def test_extract_image_metadata_reads_exif(tmp_path):
    p = tmp_path / "with_exif.jpg"
    _make_jpeg(p, with_exif=True)
    meta = extract_image_metadata(str(p))
    assert meta["exif_datetime"] == "2022:05:07 01:27:41"
    assert meta["exif_camera"] == "TestCam X100"
    assert meta["exif_gps"] is None


def test_extract_image_metadata_missing_exif_is_not_an_error(tmp_path):
    p = tmp_path / "no_exif.jpg"
    _make_jpeg(p, with_exif=False)
    meta = extract_image_metadata(str(p))
    assert meta == {"exif_datetime": None, "exif_camera": None, "exif_gps": None}


def test_extract_image_metadata_corrupt_file_is_not_an_error(tmp_path):
    p = tmp_path / "corrupt.jpg"
    p.write_bytes(b"not actually a jpeg")
    meta = extract_image_metadata(str(p))
    assert meta == {"exif_datetime": None, "exif_camera": None, "exif_gps": None}


def test_extract_video_metadata_missing_ffprobe_is_not_an_error(tmp_path):
    p = tmp_path / "video.mp4"
    p.write_bytes(b"not actually a video")
    meta = extract_video_metadata(str(p), ffprobe="C:/does/not/exist/ffprobe.exe")
    assert meta == {"exif_datetime": None, "media_duration": None}


@pytest.mark.skipif(shutil.which("ffprobe") is None, reason="ffprobe not installed")
def test_extract_video_metadata_corrupt_file_is_not_an_error(tmp_path):
    p = tmp_path / "video.mp4"
    p.write_bytes(b"not actually a video")
    meta = extract_video_metadata(str(p))
    assert meta == {"exif_datetime": None, "media_duration": None}


# --- pipeline -------------------------------------------------------------------


@pytest.fixture
def metadata_db(tmp_path):
    drive = tmp_path / "drive"
    _make_jpeg(drive / "with_exif.jpg", with_exif=True)
    _make_jpeg(drive / "no_exif.jpg", with_exif=False)
    conn = open_db(tmp_path / "db.sqlite")
    inventory.run(conn, [("drive_a", drive)], show_progress=False)
    return conn


def test_metadata_run_advances_status(metadata_db):
    stats = metadataphase.run(metadata_db, show_progress=False)
    assert stats.images_processed == 2
    rows = metadata_db.execute("SELECT status, exif_datetime, exif_camera FROM files").fetchall()
    assert all(r["status"] == "exif_done" for r in rows)
    dts = {r["exif_datetime"] for r in rows}
    assert "2022:05:07 01:27:41" in dts
    assert None in dts  # the no-exif file


def test_metadata_run_is_resumable(metadata_db):
    metadataphase.run(metadata_db, show_progress=False)
    stats2 = metadataphase.run(metadata_db, show_progress=False)
    assert stats2.images_processed == 0  # nothing left pending
