"""Tests for Phase 4 perceptual hashing and near-duplicate grouping."""

from __future__ import annotations

import io
import math

import pytest
from PIL import Image

from photodedupe import inventory, phashphase
from photodedupe.db import open_db


def _save_jpeg(path, img, quality=95):
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, "JPEG", quality=quality)


def _checkerboard(size=64):
    img = Image.new("RGB", (size, size))
    px = img.load()
    for x in range(size):
        for y in range(size):
            px[x, y] = (255, 255, 255) if (x // 8 + y // 8) % 2 == 0 else (0, 0, 0)
    return img


def _gradient(size=64):
    # Smooth, low-frequency content -- unlike a checkerboard, this survives
    # JPEG recompression (a worst-case pattern for blocky artifacts) with a
    # stable pHash. Radial (not linear-mod) so there's no hard wraparound
    # edge, which is what the recompression tests below rely on.
    img = Image.new("RGB", (size, size))
    px = img.load()
    cx, cy = size / 2, size / 2
    for x in range(size):
        for y in range(size):
            d = int(math.hypot(x - cx, y - cy) * 4) % 256
            px[x, y] = (d, (d * 2) % 256, 255 - d)
    return img


def _recompress(img, quality):
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    buf.seek(0)
    return Image.open(buf).convert("RGB")


# --- primitives ---------------------------------------------------------------


def test_phash_identical_images_zero_distance(tmp_path):
    img = _checkerboard()
    a = tmp_path / "a.jpg"
    b = tmp_path / "b.jpg"
    _save_jpeg(a, img)
    _save_jpeg(b, img)
    import imagehash

    ha = imagehash.hex_to_hash(phashphase.compute_phash(str(a)))
    hb = imagehash.hex_to_hash(phashphase.compute_phash(str(b)))
    assert ha - hb == 0


def test_phash_recompressed_image_is_near_not_identical(tmp_path):
    img = _gradient()
    original = tmp_path / "original.jpg"
    _save_jpeg(original, img, quality=95)
    recompressed = tmp_path / "recompressed.jpg"
    _save_jpeg(recompressed, _recompress(img, quality=50), quality=50)

    import imagehash

    h1 = imagehash.hex_to_hash(phashphase.compute_phash(str(original)))
    h2 = imagehash.hex_to_hash(phashphase.compute_phash(str(recompressed)))
    # Different bytes, visually near-identical: small but not necessarily zero distance.
    assert (h1 - h2) <= phashphase.FLAG_DISTANCE


def test_phash_different_images_large_distance(tmp_path):
    a = tmp_path / "checker.jpg"
    b = tmp_path / "solid.jpg"
    _save_jpeg(a, _checkerboard())
    _save_jpeg(b, Image.new("RGB", (64, 64), color=(30, 120, 200)))
    import imagehash

    ha = imagehash.hex_to_hash(phashphase.compute_phash(str(a)))
    hb = imagehash.hex_to_hash(phashphase.compute_phash(str(b)))
    assert (ha - hb) > phashphase.FLAG_DISTANCE


def test_compute_phash_corrupt_file_raises(tmp_path):
    p = tmp_path / "corrupt.jpg"
    p.write_bytes(b"not an image")
    try:
        phashphase.compute_phash(str(p))
        raised = False
    except Exception:
        raised = True
    assert raised  # caller (_safe) is what catches this, not compute_phash itself


# --- pipeline -------------------------------------------------------------------


@pytest.fixture
def phash_db(tmp_path):
    drive_a = tmp_path / "driveA"
    drive_b = tmp_path / "driveB"
    img = _gradient()
    _save_jpeg(drive_a / "photo.jpg", img, quality=95)
    _save_jpeg(drive_b / "photo_whatsapp.jpg", _recompress(img, quality=50), quality=50)
    _save_jpeg(drive_a / "unrelated.jpg", _checkerboard())

    conn = open_db(tmp_path / "db.sqlite")
    inventory.run(conn, [("drive_a", drive_a), ("drive_b", drive_b)], show_progress=False)
    return conn


def test_phash_run_advances_status_and_pipeline_finds_near_dup(phash_db):
    stats = phashphase.run(phash_db, show_progress=False)
    assert stats.hashed == 3
    rows = phash_db.execute("SELECT status FROM files").fetchall()
    assert all(r["status"] == "phash_done" for r in rows)

    groups = phashphase.find_near_duplicates(phash_db)
    assert len(groups) == 1
    g = groups[0]
    assert g["count"] == 2
    assert g["cross_drive"] is True
    names = {p.split("\\")[-1].split("/")[-1] for p in g["paths"]}
    assert names == {"photo.jpg", "photo_whatsapp.jpg"}


def test_phash_run_is_resumable(phash_db):
    phashphase.run(phash_db, show_progress=False)
    stats2 = phashphase.run(phash_db, show_progress=False)
    assert stats2.hashed == 0
