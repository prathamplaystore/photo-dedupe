"""Tests for the background pipeline orchestrator (photodedupe.runner)."""

from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from photodedupe import db, hashphase
from photodedupe.runner import BusyError, ScanRunner, disconnected_message


def _make_patterned_image(path: Path, *, size: tuple[int, int] = (256, 256), seed: int = 0) -> None:
    """Create a distinct high-contrast JPEG so pHash values are non-trivial."""
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, (25 + (seed * 37) % 180, 40 + (seed * 53) % 160, 80))
    draw = ImageDraw.Draw(img)
    w, h = size
    draw.rectangle([w // 8, h // 8, w // 2, h // 2], fill=(220, 180, 60))
    draw.ellipse(
        [w // 3 + (seed * 17) % (w // 4), h // 4, w - 16, h - 16],
        fill=(30, 90 + (seed * 29) % 150, 200),
    )
    draw.line([0, h - 1, w - 1, (seed * 23) % h], fill=(250, 250, 250), width=6)
    img.save(path, format="JPEG", quality=92)


def test_runner_completes_all_four_stages_and_builds_report(tmp_path: Path) -> None:
    photos = tmp_path / "photos"
    db_path = tmp_path / "dedupe.sqlite"

    orig = photos / "Albums" / "trip.jpg"
    exact_copy = photos / "Backup" / "trip_copy.jpg"
    _make_patterned_image(orig, size=(400, 300), seed=1)
    exact_copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(orig, exact_copy)

    # Create a smaller recompressed near-duplicate of a second photo.
    near_orig = photos / "Albums" / "sunset.jpg"
    near_wa = photos / "WhatsApp Images" / "IMG-WA001.jpg"
    _make_patterned_image(near_orig, size=(600, 450), seed=7)
    near_wa.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(near_orig) as im:
        im.resize((200, 150), Image.Resampling.LANCZOS).save(near_wa, format="JPEG", quality=65)

    runner = ScanRunner(db_path)
    try:
        runner.start([("drive_a", str(photos))])
        assert runner.wait(timeout=20.0)
        snap = runner.status()
    finally:
        runner.cancel(wait=True)

    assert snap["state"] == "completed"
    assert snap["error"] is None
    assert snap["disconnected_path"] is None

    stage_labels = [s["label"] for s in snap["stages"]]
    assert stage_labels == [
        "Finding photos & videos",
        "Checking exact copies",
        "Reading photo dates",
        "Spotting smaller & similar copies",
    ]
    assert all(s["status"] == "done" for s in snap["stages"])

    conn = db.open_db(db_path)
    try:
        file_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        report_rows = conn.execute("SELECT match_type FROM report").fetchall()
    finally:
        conn.close()

    assert file_count == 4
    match_types = {r["match_type"] for r in report_rows}
    assert "exact" in match_types
    assert "near" in match_types


def test_runner_skips_phash_when_near_matching_disabled(tmp_path: Path) -> None:
    photos = tmp_path / "photos"
    db_path = tmp_path / "dedupe.sqlite"

    orig = photos / "a.jpg"
    dup = photos / "b.jpg"
    _make_patterned_image(orig, seed=2)
    shutil.copy2(orig, dup)

    conn = db.open_db(db_path)
    try:
        db.set_settings(conn, {"near_matching_enabled": False})
    finally:
        conn.close()

    runner = ScanRunner(db_path)
    try:
        runner.start([("drive_a", str(photos))])
        assert runner.wait(timeout=15.0)
        snap = runner.status()
    finally:
        runner.cancel(wait=True)

    assert snap["state"] == "completed"
    phash_stage = next(s for s in snap["stages"] if s["id"] == "phash")
    assert phash_stage["status"] == "done"
    assert "Skipped" in phash_stage["detail"]

    conn = db.open_db(db_path)
    try:
        phash_count = conn.execute("SELECT COUNT(*) FROM files WHERE phash IS NOT NULL").fetchone()[
            0
        ]
        exact_count = conn.execute(
            "SELECT COUNT(*) FROM report WHERE match_type = 'exact'"
        ).fetchone()[0]
    finally:
        conn.close()

    assert phash_count == 0
    assert exact_count == 1


def test_runner_pause_and_resume_completes_cleanly_no_duplicate_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    photos = tmp_path / "photos"
    db_path = tmp_path / "dedupe.sqlite"

    # Create > 64 files so hashphase processes multiple CHUNK=64 chunks.
    base_img = photos / "img_000.jpg"
    _make_patterned_image(base_img, size=(64, 64), seed=3)
    raw_bytes = base_img.read_bytes()
    total_files = 90
    for i in range(1, total_files):
        p = photos / f"img_{i:03d}.jpg"
        # Vary trailing bytes so each file is unique except two exact copies.
        p.write_bytes(raw_bytes + (b"" if i == 1 else f"pad-{i}".encode()))

    entered_hash = threading.Event()
    orig_run = hashphase.run

    def slow_first_chunk(conn, **kwargs):
        orig_cb = kwargs.get("on_progress")

        def wrapped_cb(info: dict) -> None:
            if orig_cb is not None:
                orig_cb(info)
            if info.get("phase") == "quick-hash":
                entered_hash.set()
                # Brief yield so test thread can call pause() cleanly between chunks.
                time.sleep(0.08)

        kwargs["on_progress"] = wrapped_cb
        return orig_run(conn, **kwargs)

    monkeypatch.setattr(hashphase, "run", slow_first_chunk)

    runner = ScanRunner(db_path)
    try:
        runner.start([("drive_a", str(photos))])
        assert entered_hash.wait(timeout=10.0)

        paused_snap = runner.pause()
        assert paused_snap["state"] == "paused"

        # While paused, Settings/regroup must NOT deadlock or raise BusyError.
        runner.regroup_report()

        resumed_snap = runner.resume()
        assert resumed_snap["state"] == "running"
        assert runner.wait(timeout=20.0)
        final_snap = runner.status()
    finally:
        runner.cancel(wait=True)

    assert final_snap["state"] == "completed"

    conn = db.open_db(db_path)
    try:
        row_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        distinct_paths = conn.execute("SELECT COUNT(DISTINCT path) FROM files").fetchone()[0]
        unhashed = conn.execute("SELECT COUNT(*) FROM files WHERE quick_hash IS NULL").fetchone()[0]
        unchecked = conn.execute("SELECT COUNT(*) FROM files WHERE exif_checked = 0").fetchone()[0]
    finally:
        conn.close()

    assert row_count == total_files
    assert distinct_paths == total_files
    assert unhashed == 0
    assert unchecked == 0


def test_runner_missing_drive_before_start_sets_disconnected_and_resumes(tmp_path: Path) -> None:
    missing_drive = tmp_path / "USB_Backup"
    db_path = tmp_path / "dedupe.sqlite"

    runner = ScanRunner(db_path)
    try:
        snap = runner.start([("drive_a", str(missing_drive))])
        assert snap["state"] == "disconnected"
        assert snap["disconnected_path"] == str(missing_drive.resolve())
        assert snap["error"] == disconnected_message(str(missing_drive.resolve()))

        # Resuming while still unplugged stays disconnected cleanly.
        still = runner.resume()
        assert still["state"] == "disconnected"

        # Plug drive back in, add photos, and resume.
        _make_patterned_image(missing_drive / "a.jpg", seed=5)
        shutil.copy2(missing_drive / "a.jpg", missing_drive / "b.jpg")

        resumed = runner.resume()
        assert resumed["state"] == "running"
        assert runner.wait(timeout=15.0)
        done = runner.status()
    finally:
        runner.cancel(wait=True)

    assert done["state"] == "completed"
    assert done["error"] is None
    assert done["disconnected_path"] is None


def test_runner_mid_scan_drive_disconnect_pauses_and_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    drive = tmp_path / "ExternalDrive"
    stashed = tmp_path / "ExternalDrive_unplugged"
    db_path = tmp_path / "dedupe.sqlite"

    _make_patterned_image(drive / "p1.jpg", seed=11)
    shutil.copy2(drive / "p1.jpg", drive / "p2.jpg")

    disconnected_once = threading.Event()
    orig_hash_run = hashphase.run

    def disconnect_during_hash(conn, **kwargs):
        if not disconnected_once.is_set():
            disconnected_once.set()
            drive.rename(stashed)
        return orig_hash_run(conn, **kwargs)

    monkeypatch.setattr(hashphase, "run", disconnect_during_hash)

    runner = ScanRunner(db_path)
    try:
        runner.start([("drive_a", str(drive))])
        assert disconnected_once.wait(timeout=10.0)

        # Wait until runner detects the missing root and enters 'disconnected'.
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            snap = runner.status()
            if snap["state"] == "disconnected":
                break
            time.sleep(0.05)

        snap = runner.status()
        assert snap["state"] == "disconnected"
        assert snap["disconnected_path"] == str(drive.resolve())
        assert snap["error"] == disconnected_message(str(drive.resolve()))

        # Plug drive back in and click Resume.
        stashed.rename(drive)
        runner.resume()
        assert runner.wait(timeout=15.0)
        final = runner.status()
    finally:
        if stashed.exists() and not drive.exists():
            stashed.rename(drive)
        runner.cancel(wait=True)

    assert final["state"] == "completed"
    conn = db.open_db(db_path)
    try:
        hashed = conn.execute("SELECT COUNT(*) FROM files WHERE full_hash IS NOT NULL").fetchone()[
            0
        ]
        groups = conn.execute("SELECT COUNT(*) FROM report WHERE match_type = 'exact'").fetchone()[
            0
        ]
    finally:
        conn.close()

    assert hashed == 2
    assert groups == 1


def test_runner_corrupt_image_does_not_trigger_disconnected(tmp_path: Path) -> None:
    photos = tmp_path / "photos"
    db_path = tmp_path / "dedupe.sqlite"

    _make_patterned_image(photos / "good_1.jpg", seed=12)
    shutil.copy2(photos / "good_1.jpg", photos / "good_2.jpg")
    (photos / "corrupt.jpg").write_bytes(b"definitely-not-a-valid-jpeg-header-12345")

    runner = ScanRunner(db_path)
    try:
        runner.start([("drive_a", str(photos))])
        assert runner.wait(timeout=15.0)
        snap = runner.status()
    finally:
        runner.cancel(wait=True)

    assert snap["state"] == "completed"
    assert snap["disconnected_path"] is None
    assert snap["error"] is None

    conn = db.open_db(db_path)
    try:
        groups = conn.execute("SELECT COUNT(*) FROM report").fetchone()[0]
    finally:
        conn.close()
    assert groups == 1


def test_runner_strips_quotes_rejects_files_and_dedupes_windows_case(tmp_path: Path) -> None:
    photos = tmp_path / "FamilyPhotos"
    db_path = tmp_path / "dedupe.sqlite"
    solo = photos / "solo.jpg"
    _make_patterned_image(solo, seed=3)

    runner = ScanRunner(db_path)
    try:
        # Plain relative non-existent words fail immediately without locking Undo in 'disconnected'.
        with pytest.raises(ValueError, match="couldn't find a folder"):
            runner.start([("drive_a", "My Pictures")])
        assert runner.status()["state"] == "idle"

        # Passing a single file path fails immediately instead of wiping previous review.
        with pytest.raises(ValueError, match="single file"):
            runner.start([("drive_a", str(solo))])
        assert runner.status()["state"] == "idle"

        # Quoted Explorer "Copy as path" + duplicate casing deduplicate to 1 root (0 self-dupes).
        runner.start(
            [
                ("drive_a", f'"{photos}"'),
                ("drive_b", str(photos).lower() + os.sep),
            ]
        )
        assert runner.wait(timeout=15.0)
        snap = runner.status()
        assert snap["state"] == "completed"
        assert len(snap["drives"]) == 1
    finally:
        runner.cancel(wait=True)

    conn = db.open_db(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM report").fetchone()[0] == 0
    finally:
        conn.close()


def test_runner_regroup_raises_busy_while_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    photos = tmp_path / "photos"
    db_path = tmp_path / "dedupe.sqlite"
    _make_patterned_image(photos / "only.jpg", seed=1)

    in_hash = threading.Event()
    release_hash = threading.Event()
    orig_hash_run = hashphase.run

    def blocking_hash(conn, **kwargs):
        in_hash.set()
        release_hash.wait(timeout=5.0)
        return orig_hash_run(conn, **kwargs)

    monkeypatch.setattr(hashphase, "run", blocking_hash)

    runner = ScanRunner(db_path)
    try:
        runner.start([("drive_a", str(photos))])
        assert in_hash.wait(timeout=10.0)
        with pytest.raises(BusyError):
            runner.regroup_report()
    finally:
        release_hash.set()
        runner.cancel(wait=True)
