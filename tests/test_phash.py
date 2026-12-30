"""Tests for Phase 4 perceptual hashing and near-duplicate grouping."""

from __future__ import annotations

import io
import math
import os
import time

import pytest
from PIL import Image, ImageDraw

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


def _asymmetric_portrait(width=240, height=360):
    """Distinctive asymmetric portrait photo where 90° rotation changes pHash dramatically."""
    img = Image.new("RGB", (width, height), color=(30, 60, 110))
    draw = ImageDraw.Draw(img)
    # Bright sun in top-left, dark hills at bottom, diagonal stripe
    draw.ellipse((20, 20, 120, 120), fill=(250, 220, 80))
    draw.rectangle((0, int(height * 0.65), width, height), fill=(20, 90, 40))
    draw.polygon(
        [(0, height), (width // 2, int(height * 0.35)), (width, height)], fill=(180, 70, 50)
    )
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
    try:
        yield conn
    finally:
        conn.close()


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


def test_exif_rotated_portrait_matches_whatsapp_copy_90_days_later(tmp_path):
    """4 MB EXIF-rotated portrait matches 180 KB rotation-baked WhatsApp copy 90 days later."""
    drive_a = tmp_path / "driveA" / "Trip"
    drive_b = tmp_path / "driveB" / "WhatsApp Images"
    drive_a.mkdir(parents=True)
    drive_b.mkdir(parents=True)

    upright = _asymmetric_portrait(240, 360)
    # Camera stored pixels rotated 90° CCW with EXIF Orientation=6 (rotate 90° CW on view).
    stored_raw = upright.rotate(90, expand=True)
    exif = Image.Exif()
    exif[274] = 6  # Orientation = Rotate 90 CW
    exif[271] = "PhoneCam"

    orig_path = drive_a / "IMG_1001.jpg"
    stored_raw.save(orig_path, "JPEG", quality=98, exif=exif)
    # Pad trailing bytes after JPEG EOI so file size is ~4 MB while image stays valid.
    with open(orig_path, "ab") as fh:
        fh.write(b"\x00" * (4_000_000 - orig_path.stat().st_size))

    # WhatsApp copy: rotation baked upright into pixels, EXIF stripped, lower quality, ~180 KB.
    wa_path = drive_b / "IMG-WA0001.jpg"
    wa_img = upright.resize((160, 240))
    wa_img.save(wa_path, "JPEG", quality=55)
    with open(wa_path, "ab") as fh:
        fh.write(b"\x00" * (180_000 - wa_path.stat().st_size))

    # Unrelated image that must not be grouped.
    unrelated_path = drive_a / "unrelated.jpg"
    _save_jpeg(unrelated_path, _checkerboard(240), quality=90)

    # Set mtimes 90 days apart (way beyond the legacy 24h window).
    now = time.time()
    os.utime(orig_path, (now - 90 * 86400, now - 90 * 86400))
    os.utime(wa_path, (now, now))

    conn = open_db(tmp_path / "db.sqlite")
    try:
        inventory.run(
            conn, [("drive_a", drive_a.parent), ("drive_b", drive_b.parent)], show_progress=False
        )
        phashphase.run(conn, show_progress=False)

        groups = phashphase.find_near_duplicates(conn, max_distance=7)
        assert len(groups) == 1
        g = groups[0]
        assert g["match_type"] == "near"
        assert g["count"] == 2
        assert g["max_distance"] <= 7
        assert {os.path.basename(p) for p in g["paths"]} == {"IMG_1001.jpg", "IMG-WA0001.jpg"}
    finally:
        conn.close()


def test_star_verification_blocks_transitive_chaining_and_deduplicates_identical_hashes(tmp_path):
    """A-B-C chain with d(A,B)=6, d(B,C)=6, d(A,C)=12 must NOT merge A and C."""
    conn = open_db(tmp_path / "chain.sqlite")
    try:
        # 64-bit hashes:
        # A = 0x0000000000000000
        # B = 0x000000000000003f  (6 bits from A)
        # C = 0x0000000000000fff  (6 bits from B, 12 bits from A)
        # Also add two identical blank/flat images far from A/B/C: 0xffffffffffffffff
        rows = [
            ("drive_a", "/p/A.jpg", 4_000_000, 100.0, ".jpg", "0000000000000000", "phash_done"),
            ("drive_a", "/p/B.jpg", 2_000_000, 101.0, ".jpg", "000000000000003f", "phash_done"),
            ("drive_a", "/p/C.jpg", 1_000_000, 102.0, ".jpg", "0000000000000fff", "phash_done"),
            ("drive_a", "/p/blank1.jpg", 50_000, 103.0, ".jpg", "ffffffffffffffff", "phash_done"),
            ("drive_b", "/p/blank2.jpg", 50_000, 104.0, ".jpg", "ffffffffffffffff", "phash_done"),
        ]
        conn.executemany(
            "INSERT INTO files (drive_label, path, size_bytes, mtime, ext, phash, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()

        groups = phashphase.find_near_duplicates(conn, max_distance=7)
        path_sets = [set(g["paths"]) for g in groups]
        assert {"/p/A.jpg", "/p/B.jpg"} in path_sets
        assert {"/p/blank1.jpg", "/p/blank2.jpg"} in path_sets
        # C must not be chained into A's group!
        assert not any("/p/A.jpg" in s and "/p/C.jpg" in s for s in path_sets)
        assert all(g["max_distance"] <= 7 for g in groups)

        # At Loose (max_distance=10), a 9-bit neighbor IS matched via 2-bit MIH.
        conn.execute(
            "INSERT INTO files (drive_label, path, size_bytes, mtime, ext, phash, status) "
            "VALUES ('drive_b', '/p/D_9bit.jpg', 500000, 105.0, '.jpg', '00000000000001ff', 'phash_done')"
        )
        conn.commit()
        loose_groups = phashphase.find_near_duplicates(conn, max_distance=10)
        assert any("/p/A.jpg" in g["paths"] and "/p/D_9bit.jpg" in g["paths"] for g in loose_groups)
    finally:
        conn.close()


def test_mih_edges_match_brute_force_across_strict_balanced_loose():
    """Verify 4x16-bit MIH finds the exact same edge set as brute force for d=4, 7, 10."""
    import random

    rng = random.Random(42)
    base = [rng.getrandbits(64) for _ in range(30)]
    hashes = list(base)
    # Plant controlled neighbors at distances 1..11 across all 4 bands.
    for h in base[:15]:
        for k in (1, 4, 7, 8, 10, 11):
            bits = rng.sample(range(64), k)
            mask = 0
            for b in bits:
                mask |= 1 << b
            hashes.append(h ^ mask)
    unique = list(dict.fromkeys(hashes))

    for d in (4, 7, 10):
        expected = {
            (u, v)
            for u in range(len(unique))
            for v in range(u + 1, len(unique))
            if (unique[u] ^ unique[v]).bit_count() <= d
        }
        got = set(phashphase._mih_edges(unique, d))
        assert got == expected, f"MIH mismatch at max_distance={d}"
