"""Tests for Slice 2: reversible quarantine, safety guards, undo, and CLI apply."""

from __future__ import annotations

import csv
import errno
import os
import shutil
import sqlite3
import time
from pathlib import Path

import pytest

from photodedupe import (
    cli,
    db,
    hashphase,
    inventory,
    metadataphase,
    phashphase,
    quarantine,
    reportphase,
)
from photodedupe.db import open_db
from tests.test_phash import (
    _asymmetric_portrait,
    _checkerboard,
    _gradient,
    _recompress,
    _save_jpeg,
)


def _run_pipeline(conn, drives: list[tuple[str, Path]]) -> list[dict]:
    inventory.run(conn, drives, show_progress=False)
    hashphase.run(conn, show_progress=False)
    metadataphase.run(conn, show_progress=False)
    phashphase.run(conn, show_progress=False)
    rows = reportphase.build_report(conn)
    reportphase.save_to_db(conn, rows)
    return rows


def _make_mixed_fixture(tmp_path: Path):
    """Create a 2-drive library with one exact group and one near group."""
    drive_a = tmp_path / "driveA"
    drive_b = tmp_path / "driveB"
    img_exact = _asymmetric_portrait()
    img_near = _gradient(256)

    # Exact duplicate pair across drives
    orig_exact = drive_a / "Trip" / "exact_orig.jpg"
    dup_exact = drive_b / "Camera Roll" / "exact_dup.jpg"
    _save_jpeg(orig_exact, img_exact, quality=95)
    dup_exact.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(orig_exact, dup_exact)

    # Near duplicate pair (high-quality original vs smaller WhatsApp copy)
    orig_near = drive_a / "Holiday" / "near_orig.jpg"
    wa_near = drive_b / "WhatsApp" / "IMG-WA0001.jpg"
    _save_jpeg(orig_near, img_near, quality=95)
    _save_jpeg(wa_near, _recompress(img_near, quality=45), quality=45)

    db_path = tmp_path / "dedupe.sqlite"
    conn = open_db(db_path)
    rows = _run_pipeline(conn, [("drive_a", drive_a), ("drive_b", drive_b)])
    return {
        "db_path": db_path,
        "conn": conn,
        "drive_a": drive_a,
        "drive_b": drive_b,
        "orig_exact": orig_exact,
        "dup_exact": dup_exact,
        "orig_near": orig_near,
        "wa_near": wa_near,
        "rows": rows,
    }


# ---------------------------------------------------------------------------
# 1. Modes: exact_only vs approved (with decision keep_path override) vs csv
# ---------------------------------------------------------------------------


def test_exact_only_moves_exact_and_leaves_unreviewed_near_untouched(tmp_path):
    fx = _make_mixed_fixture(tmp_path)
    conn = fx["conn"]
    try:
        plan = quarantine.plan_quarantine(conn, mode="exact_only")
        assert plan["total_files"] == 1
        assert plan["breakdown"]["exact_groups"] == 1
        assert plan["breakdown"]["exact_files"] == 1
        assert plan["breakdown"]["similar_files"] == 0
        assert plan["breakdown"]["skipped_groups"] == 1

        res = quarantine.apply_quarantine(conn, mode="exact_only")
        assert res["batch_id"] is not None
        assert res["moved"] == 1
        assert res["skipped"] == 0
        assert res["errors"] == 0

        # Exact keeper survives; exact duplicate moved into drive_b/_duplicates_review/
        assert fx["orig_exact"].is_file()
        assert not fx["dup_exact"].exists()
        expected_dest = (
            fx["drive_b"] / quarantine.QUARANTINE_DIR_NAME / "Camera Roll" / "exact_dup.jpg"
        )
        assert expected_dest.is_file()

        # Near group was NOT touched
        assert fx["orig_near"].is_file()
        assert fx["wa_near"].is_file()

        # Manifest CSV written and flushed with expected header & row
        manifest = fx["drive_b"] / quarantine.QUARANTINE_DIR_NAME / quarantine.MANIFEST_FILENAME
        assert manifest.is_file()
        with open(manifest, encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
        assert len(rows) == 1
        assert rows[0]["batch_id"] == str(res["batch_id"])
        assert rows[0]["status"] == "moved"
        assert os.path.abspath(rows[0]["source_path"]) == os.path.abspath(str(fx["dup_exact"]))
        assert os.path.abspath(rows[0]["dest_path"]) == os.path.abspath(str(expected_dest))
    finally:
        conn.close()


def test_exact_only_includes_exact_copies_absorbed_into_near_row(tmp_path):
    """If an exact pair was folded into a near group, exact_only still moves the absorbed exact copy."""
    from PIL import Image

    drive_a = tmp_path / "driveA"
    drive_b = tmp_path / "driveB"
    img = _gradient(256)
    exif = Image.Exif()
    exif[0x0110] = "TestCam"
    (drive_a / "Trip").mkdir(parents=True)
    orig = drive_a / "Trip" / "original.jpg"
    img.save(orig, "JPEG", quality=95, exif=exif)

    small_a = drive_b / "WhatsApp" / "small.jpg"
    small_b = drive_b / "WhatsApp" / "small (1).jpg"
    _save_jpeg(small_a, _recompress(img, quality=40), quality=40)
    shutil.copy2(small_a, small_b)

    conn = open_db(tmp_path / "dedupe.sqlite")
    try:
        rows = _run_pipeline(conn, [("drive_a", drive_a), ("drive_b", drive_b)])
        assert len(rows) == 1
        assert rows[0]["match_type"] == "near"
        assert len(rows[0]["exact_remove_paths"]) == 1

        plan = quarantine.plan_quarantine(conn, mode="exact_only")
        assert plan["total_files"] == 1
        assert plan["breakdown"]["exact_files"] == 1
        assert plan["breakdown"]["similar_files"] == 0

        res = quarantine.apply_quarantine(conn, mode="exact_only")
        assert res["moved"] == 1
        # Original AND the non-exact near sibling both survive!
        assert orig.is_file()
        surviving_small = sum(1 for p in (small_a, small_b) if p.is_file())
        assert surviving_small == 1
    finally:
        conn.close()


def test_default_approved_mode_only_moves_approved_groups_and_honors_keep_override(tmp_path):
    fx = _make_mixed_fixture(tmp_path)
    conn = fx["conn"]
    try:
        # With zero approvals, nothing moves
        res_empty = quarantine.apply_quarantine(conn, mode="approved")
        assert res_empty["batch_id"] is None
        assert res_empty["moved"] == 0

        # Approve ONLY the near group, AND swap keep_path to the smaller WhatsApp copy
        near_row = next(r for r in fx["rows"] if r["match_type"] == "near")
        conn.execute(
            "INSERT INTO group_decisions (group_key, status, keep_path, strategy, updated_at) "
            "VALUES (?, 'approved', ?, 'keep_smaller', ?)",
            (near_row["group_key"], str(fx["wa_near"]), time.time()),
        )
        conn.commit()

        plan = quarantine.plan_quarantine(conn, mode="approved")
        assert len(plan["groups"]) == 1
        assert plan["groups"][0]["keep_path"] == str(fx["wa_near"])
        assert plan["groups"][0]["remove_paths"] == [str(fx["orig_near"])]
        assert plan["breakdown"]["similar_groups"] == 1
        assert plan["breakdown"]["skipped_groups"] == 1

        res = quarantine.apply_quarantine(conn, mode="approved")
        assert res["moved"] == 1
        assert fx["wa_near"].is_file()
        assert not fx["orig_near"].exists()
        assert (
            fx["drive_a"] / quarantine.QUARANTINE_DIR_NAME / "Holiday" / "near_orig.jpg"
        ).is_file()
        # Unapproved exact group remained untouched
        assert fx["orig_exact"].is_file()
        assert fx["dup_exact"].is_file()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 2. Safety guards: samefile, modified since scan, missing keeper / last copy
# ---------------------------------------------------------------------------


def test_guard_blocks_samefile_overlapping_or_alias_move(tmp_path):
    """If src and keep_path resolve to the same physical file, refuse to move it."""
    drive_a = tmp_path / "driveA"
    orig = drive_a / "photo.jpg"
    alias = drive_a / "alias_photo.jpg"
    _save_jpeg(orig, _gradient(128), quality=90)
    os.link(orig, alias)  # same inode/file ID as orig

    conn = open_db(tmp_path / "samefile.sqlite")
    try:
        st = os.stat(orig)
        conn.execute(
            "INSERT INTO scan_roots (drive_label, root_path, updated_at) VALUES (?, ?, ?)",
            ("drive_a", str(drive_a), time.time()),
        )
        conn.executemany(
            "INSERT INTO files (drive_label, path, size_bytes, mtime, ext, full_hash, status) "
            "VALUES (?, ?, ?, ?, '.jpg', 'deadbeef', 'hashed')",
            [
                ("drive_a", str(orig), st.st_size, st.st_mtime),
                ("drive_a", str(alias), st.st_size, st.st_mtime),
            ],
        )
        rows = reportphase.build_report(conn)
        reportphase.save_to_db(conn, rows)
        conn.commit()

        res = quarantine.apply_quarantine(conn, mode="exact_only")
        assert res["moved"] == 0
        assert res["batch_id"] is None
        assert res["skipped"] == 1
        assert res["details"][0]["status"] == "skipped_samefile"
        assert orig.is_file()
        assert alias.is_file()
    finally:
        conn.close()


def test_guard_blocks_modified_since_scan(tmp_path):
    fx = _make_mixed_fixture(tmp_path)
    conn = fx["conn"]
    try:
        # Case A: mtime shifts by +60s while size stays identical
        st = os.stat(fx["dup_exact"])
        os.utime(fx["dup_exact"], (st.st_atime, st.st_mtime + 60.0))

        res_mtime = quarantine.apply_quarantine(conn, mode="exact_only")
        assert res_mtime["moved"] == 0
        assert res_mtime["batch_id"] is None
        assert res_mtime["skipped"] == 1
        assert res_mtime["details"][0]["status"] == "skipped_modified"
        assert fx["dup_exact"].is_file()

        # Case B: restore mtime, but append bytes so size changes
        with open(fx["dup_exact"], "ab") as fh:
            fh.write(b"EXTRA_BYTES")
        os.utime(fx["dup_exact"], (st.st_atime, st.st_mtime))

        res_size = quarantine.apply_quarantine(conn, mode="exact_only")
        assert res_size["moved"] == 0
        assert res_size["skipped"] == 1
        assert res_size["details"][0]["status"] == "skipped_modified"
        assert fx["dup_exact"].is_file()
    finally:
        conn.close()


def test_guard_blocks_missing_keeper_and_keeper_in_remove_list(tmp_path):
    fx = _make_mixed_fixture(tmp_path)
    conn = fx["conn"]
    try:
        # Guard 1: keeper deleted externally -> refuse to move the last surviving copy
        os.unlink(fx["orig_exact"])
        res_missing = quarantine.apply_quarantine(conn, mode="exact_only")
        assert res_missing["moved"] == 0
        assert res_missing["batch_id"] is None
        assert res_missing["skipped"] == 1
        assert res_missing["details"][0]["status"] == "skipped_missing_keeper"
        assert fx["dup_exact"].is_file()

        # Guard 2: malformed CSV puts keeper in recommended_remove -> refuse whole group
        bad_csv = tmp_path / "bad.csv"
        with open(bad_csv, "w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["match_type", "recommended_keep", "recommended_remove"])
            w.writerow(
                [
                    "near",
                    str(fx["orig_near"]),
                    f"{fx['orig_near']} | {fx['wa_near']}",
                ]
            )
        res_bad = quarantine.apply_quarantine(conn, mode="csv", report_csv=bad_csv)
        assert res_bad["moved"] == 0
        assert res_bad["batch_id"] is None
        assert res_bad["skipped"] == 2
        assert all(d["status"] == "skipped_keeper_in_remove" for d in res_bad["details"])
        assert fx["orig_near"].is_file()
        assert fx["wa_near"].is_file()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 3. Collision naming, no-overwrite fallback, idempotency, rescan consistency
# ---------------------------------------------------------------------------


def test_collision_appends_suffix_and_never_overwrites(tmp_path):
    fx = _make_mixed_fixture(tmp_path)
    conn = fx["conn"]
    try:
        preexisting = (
            fx["drive_b"] / quarantine.QUARANTINE_DIR_NAME / "Camera Roll" / "exact_dup.jpg"
        )
        preexisting.parent.mkdir(parents=True, exist_ok=True)
        preexisting.write_bytes(b"DO_NOT_OVERWRITE_ME")

        res = quarantine.apply_quarantine(conn, mode="exact_only")
        assert res["moved"] == 1
        assert preexisting.read_bytes() == b"DO_NOT_OVERWRITE_ME"

        suffixed = (
            fx["drive_b"] / quarantine.QUARANTINE_DIR_NAME / "Camera Roll" / "exact_dup (1).jpg"
        )
        assert suffixed.is_file()
        assert res["details"][0]["dest_path"] == str(suffixed)

        # Undo restores from exact_dup (1).jpg back to exact_dup.jpg without touching preexisting
        undo_res = quarantine.undo_batch(conn)
        assert undo_res["restored"] == 1
        assert fx["dup_exact"].is_file()
        assert not suffixed.exists()
        assert preexisting.read_bytes() == b"DO_NOT_OVERWRITE_ME"
    finally:
        conn.close()


def test_move_without_overwrite_exdev_fallback_and_cleanup_on_failure(tmp_path, monkeypatch):
    """Simulate exFAT/FAT32/EXDEV where os.link fails; verify O_CREAT|O_EXCL copy+verify+unlink."""
    src = tmp_path / "src.jpg"
    dest = tmp_path / "out" / "dst.jpg"
    payload = b"\xff\xd8\xff\xe0" + b"binary\n\r\nphoto-data" * 500
    src.write_bytes(payload)

    # Pre-create dest so fallback must pick dst (1).jpg without overwriting dst.jpg
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"EXISTING_FILE")

    def fake_link(_src, _dst):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(os, "link", fake_link)

    actual = quarantine._move_without_overwrite(str(src), str(dest))
    assert actual == str(tmp_path / "out" / "dst (1).jpg")
    assert not src.exists()
    assert dest.read_bytes() == b"EXISTING_FILE"
    assert Path(actual).read_bytes() == payload

    # Now simulate a copy failure mid-stream and verify partial candidate is cleaned up
    src2 = tmp_path / "src2.jpg"
    dest2 = tmp_path / "out" / "fail.jpg"
    src2.write_bytes(b"hello world")

    def failing_copyfileobj(_src_fh, _dst_fh, length=0):
        raise OSError("simulated I/O failure")

    monkeypatch.setattr(shutil, "copyfileobj", failing_copyfileobj)
    with pytest.raises(OSError, match="simulated I/O failure"):
        quarantine._move_without_overwrite(str(src2), str(dest2))
    assert src2.is_file()
    assert not dest2.exists()


def test_double_apply_is_idempotent_and_rescan_after_apply_and_undo(tmp_path):
    fx = _make_mixed_fixture(tmp_path)
    conn = fx["conn"]
    try:
        exact_before = [r for r in fx["rows"] if r["match_type"] == "exact"]
        assert len(exact_before) == 1
        orig_group_key = exact_before[0]["group_key"]

        # First apply moves exact duplicate
        first = quarantine.apply_quarantine(conn, mode="exact_only")
        assert first["moved"] == 1
        assert first["batch_id"] == 1

        # Second apply without rescanning is a safe no-op
        second = quarantine.apply_quarantine(conn, mode="exact_only")
        assert second["moved"] == 0
        assert second["batch_id"] is None
        assert second["skipped"] == 1
        assert second["details"][0]["status"] == "skipped_missing"

        # Rescan after apply: quarantined folder is ignored and pruned file disappears from exact groups
        rows_after_apply = _run_pipeline(
            conn, [("drive_a", fx["drive_a"]), ("drive_b", fx["drive_b"])]
        )
        assert [r for r in rows_after_apply if r["match_type"] == "exact"] == []

        # Undo restores file to exact original path
        undo_res = quarantine.undo_batch(conn)
        assert undo_res["batch_id"] == first["batch_id"]
        assert undo_res["restored"] == 1
        assert undo_res["conflicts"] == 0
        assert fx["dup_exact"].is_file()

        # Rescan after undo: exact duplicate group reappears with identical group_key
        rows_after_undo = _run_pipeline(
            conn, [("drive_a", fx["drive_a"]), ("drive_b", fx["drive_b"])]
        )
        exact_after_undo = [r for r in rows_after_undo if r["match_type"] == "exact"]
        assert len(exact_after_undo) == 1
        assert exact_after_undo[0]["group_key"] == orig_group_key
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 4. Undo restores exact paths & handles occupied original_path safely
# ---------------------------------------------------------------------------


def test_undo_conflict_skips_occupied_path_without_overwriting(tmp_path):
    fx = _make_mixed_fixture(tmp_path)
    conn = fx["conn"]
    try:
        res = quarantine.apply_quarantine(conn, mode="exact_only")
        assert res["moved"] == 1
        q_dest = Path(res["details"][0]["dest_path"])
        assert q_dest.is_file()
        orig_bytes = q_dest.read_bytes()

        # A brand-new file now occupies the original path
        fx["dup_exact"].write_bytes(b"BRAND_NEW_USER_PHOTO")

        undo_res = quarantine.undo_batch(conn)
        assert undo_res["batch_id"] == res["batch_id"]
        assert undo_res["restored"] == 0
        assert undo_res["conflicts"] == 1
        assert undo_res["fully_undone"] is False
        assert undo_res["details"][0]["status"] == "undo_conflict"

        # New file was NOT overwritten; quarantined file stays safe in quarantine
        assert fx["dup_exact"].read_bytes() == b"BRAND_NEW_USER_PHOTO"
        assert q_dest.is_file()
        assert q_dest.read_bytes() == orig_bytes

        # Batch is NOT marked undone while a conflict remains
        batch_row = conn.execute(
            "SELECT undone_at FROM quarantine_batches WHERE batch_id = ?", (res["batch_id"],)
        ).fetchone()
        assert batch_row["undone_at"] is None

        # Once user removes the conflicting file, running undo again finishes cleanly
        os.unlink(fx["dup_exact"])
        retry = quarantine.undo_batch(conn)
        assert retry["restored"] == 1
        assert retry["conflicts"] == 0
        assert retry["fully_undone"] is True
        assert fx["dup_exact"].read_bytes() == orig_bytes
        assert not q_dest.exists()

        # Empty subdirectory inside _duplicates_review was cleaned up, while applied_log.csv remains
        assert not (fx["drive_b"] / quarantine.QUARANTINE_DIR_NAME / "Camera Roll").exists()
        assert (
            fx["drive_b"] / quarantine.QUARANTINE_DIR_NAME / quarantine.MANIFEST_FILENAME
        ).is_file()

        batch_row2 = conn.execute(
            "SELECT undone_at FROM quarantine_batches WHERE batch_id = ?", (res["batch_id"],)
        ).fetchone()
        assert batch_row2["undone_at"] is not None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 5. Legacy v1 DB fallback (no scan_roots rows) & DB schema checks
# ---------------------------------------------------------------------------


def test_legacy_v1_db_without_scan_roots_resolves_per_drive_quarantine(tmp_path):
    """A DB migrated from v1 has no scan_roots rows; resolve_source_root infers commonpath."""
    drive_a = tmp_path / "legacyA"
    drive_b = tmp_path / "legacyB"
    img = _gradient(128)

    a1 = drive_a / "2023" / "a.jpg"
    a2 = drive_a / "2024" / "other.jpg"
    b1 = drive_b / "Exports" / "copy.jpg"
    _save_jpeg(a1, img, quality=90)
    _save_jpeg(a2, _checkerboard(128), quality=90)
    b1.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(a1, b1)

    conn = open_db(tmp_path / "legacy.sqlite")
    try:
        _run_pipeline(conn, [("drive_a", drive_a), ("drive_b", drive_b)])
        # Simulate v1 DB upgrade: wipe scan_roots completely
        conn.execute("DELETE FROM scan_roots")
        conn.commit()

        # drive_a has 2 files under legacyA/2023 and legacyA/2024 -> commonpath is legacyA
        root_a = quarantine.resolve_source_root(conn, "drive_a", str(a1))
        assert os.path.normcase(root_a) == os.path.normcase(str(drive_a))

        # drive_b has only 1 file -> parent dir legacyB/Exports
        root_b = quarantine.resolve_source_root(conn, "drive_b", str(b1))
        assert os.path.normcase(root_b) == os.path.normcase(str(b1.parent))

        res = quarantine.apply_quarantine(conn, mode="exact_only")
        assert res["moved"] == 1
        assert (b1.parent / quarantine.QUARANTINE_DIR_NAME / "copy.jpg").is_file()
        assert a1.is_file()
    finally:
        conn.close()


def test_resolve_source_root_handles_cross_drive_value_error(tmp_path, monkeypatch):
    conn = open_db(tmp_path / "cross.sqlite")
    try:
        p1 = str(tmp_path / "folderA" / "a.jpg")
        p2 = str(tmp_path / "folderB" / "b.jpg")
        conn.executemany(
            "INSERT INTO files (drive_label, path, size_bytes, mtime, ext) VALUES (?, ?, 10, 1.0, '.jpg')",
            [("drive_x", p1), ("drive_x", p2)],
        )
        conn.commit()

        def raise_value_error(_paths):
            raise ValueError("Paths don't have the same drive")

        monkeypatch.setattr(os.path, "commonpath", raise_value_error)
        root = quarantine.resolve_source_root(conn, "drive_x", p1)
        assert os.path.normcase(root) == os.path.normcase(str(tmp_path / "folderA"))
    finally:
        conn.close()


def test_db_schema_has_required_indexes_and_fk(tmp_path):
    conn = open_db(tmp_path / "schema.sqlite")
    try:
        indexes = {
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "idx_report_group_key" in indexes
        assert "idx_quarantine_moves_batch_id" in indexes

        # Verify FOREIGN KEY constraint rejects invalid batch_id
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO quarantine_moves "
                "(batch_id, group_key, source_path, dest_path, size_bytes, status) "
                "VALUES (9999, 'k', '/a', '/b', 1, 'moved')"
            )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 6. CLI apply (--dry-run, --exact-only, default, --report, --undo) & --max-distance
# ---------------------------------------------------------------------------


def test_cli_apply_dry_run_exact_only_and_undo(tmp_path, capsys):
    fx = _make_mixed_fixture(tmp_path)
    db_path = str(fx["db_path"])
    fx["conn"].close()

    # Default apply with no approvals prints calm guidance and exits 0
    rc = cli.main(["apply", "--db", db_path])
    assert rc == 0
    out = capsys.readouterr().out
    assert "No approved duplicate groups" in out
    assert "photodedupe ui" in out

    # Dry run does not move any files
    rc = cli.main(["apply", "--db", db_path, "--exact-only", "--dry-run"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "would move:" in out.lower()
    assert "no files were moved" in out.lower()
    assert fx["dup_exact"].is_file()

    # Real --exact-only apply moves exact duplicate and prints undo instruction
    rc = cli.main(["apply", "--db", db_path, "--exact-only"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Quarantine complete" in out
    assert "--undo" in out
    assert not fx["dup_exact"].exists()
    assert fx["orig_exact"].is_file()
    assert fx["orig_near"].is_file()
    assert fx["wa_near"].is_file()

    # Undo restores the file cleanly
    rc = cli.main(["apply", "--db", db_path, "--undo"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Undo complete" in out
    assert "restored:  1" in out
    assert fx["dup_exact"].is_file()

    # Undo when nothing left to undo exits cleanly
    rc = cli.main(["apply", "--db", db_path, "--undo"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "No quarantine batches to undo" in out


def test_cli_apply_report_csv_and_max_distance_flags(tmp_path, capsys):
    fx = _make_mixed_fixture(tmp_path)
    db_path = str(fx["db_path"])
    fx["conn"].close()

    report_csv = tmp_path / "reviewed.csv"
    rc = cli.main(["phash", "--db", db_path, "--max-distance", "4", "--no-progress"])
    assert rc == 0
    capsys.readouterr()

    rc = cli.main(["report", "--db", db_path, "--max-distance", "7", "--out", str(report_csv)])
    assert rc == 0
    capsys.readouterr()
    assert report_csv.is_file()

    rc = cli.main(["apply", "--db", db_path, "--report", str(report_csv)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Quarantine complete" in out
    assert not fx["dup_exact"].exists()
    assert not fx["wa_near"].exists()
    assert fx["orig_exact"].is_file()
    assert fx["orig_near"].is_file()

    # Undo by explicit batch_id = 1
    rc = cli.main(["apply", "--db", db_path, "--undo", "1"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Undo complete for batch #1" in out
    assert fx["dup_exact"].is_file()
    assert fx["wa_near"].is_file()


def test_cli_apply_rejects_conflicting_flags(tmp_path, capsys):
    db_path = str(tmp_path / "empty.sqlite")
    conn = db.open_db(db_path)
    conn.close()

    rc = cli.main(["apply", "--db", db_path, "--exact-only", "--undo"])
    assert rc == 2
    assert "cannot be combined" in capsys.readouterr().err

    rc = cli.main(["apply", "--db", db_path, "--exact-only", "--report", "r.csv"])
    assert rc == 2
    assert "not both" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 7. Check-pass regressions: snapshot verification, skips, swap distance, locked CSV
# ---------------------------------------------------------------------------


def test_apply_checks_reviewed_members_json_snapshot_not_rescan_files_table(tmp_path):
    """Replacing a file + partial rescan must NOT bypass modification check against reviewed report."""
    fx = _make_mixed_fixture(tmp_path)
    conn = fx["conn"]
    try:
        exact_row = conn.execute("SELECT * FROM report WHERE match_type = 'exact'").fetchone()
        conn.execute(
            "INSERT INTO group_decisions (group_key, status, keep_path, strategy, updated_at) "
            "VALUES (?, 'approved', ?, 'manual', 1.0)",
            (exact_row["group_key"], exact_row["recommended_keep"]),
        )
        conn.commit()

        # Replace the duplicate file with a brand new unique photo, then run ONLY inventory
        # (simulating a partial/paused rescan that updated `files` without rebuilding `report`).
        fx["dup_exact"].write_bytes(b"brand-new-unique-family-photo-content-xyz" * 20)
        inventory.run(conn, [("drive_a", fx["drive_a"])], show_progress=False)

        res = quarantine.apply_quarantine(conn, mode="approved")
        assert res["moved"] == 0
        assert any(d["status"] == "skipped_modified" for d in res["details"])
        assert fx["dup_exact"].is_file()
    finally:
        conn.close()


def test_apply_skips_group_when_keeper_modified_since_review(tmp_path):
    fx = _make_mixed_fixture(tmp_path)
    conn = fx["conn"]
    try:
        exact_row = conn.execute("SELECT * FROM report WHERE match_type = 'exact'").fetchone()
        conn.execute(
            "INSERT INTO group_decisions (group_key, status, keep_path, strategy, updated_at) "
            "VALUES (?, 'approved', ?, 'manual', 1.0)",
            (exact_row["group_key"], exact_row["recommended_keep"]),
        )
        conn.commit()

        fx["orig_exact"].write_bytes(b"overwritten-keeper" * 50)
        res = quarantine.apply_quarantine(conn, mode="approved")
        assert res["moved"] == 0
        assert any(d["status"] == "skipped_modified_keeper" for d in res["details"])
        assert fx["dup_exact"].is_file()
    finally:
        conn.close()


def test_exact_only_respects_skipped_groups_and_manual_keeper(tmp_path):
    fx = _make_mixed_fixture(tmp_path)
    conn = fx["conn"]
    try:
        exact_row = conn.execute("SELECT * FROM report WHERE match_type = 'exact'").fetchone()
        # Mark exact group skipped -> exact_only must leave both copies untouched.
        conn.execute(
            "INSERT INTO group_decisions (group_key, status, keep_path, strategy, updated_at) "
            "VALUES (?, 'skipped', ?, 'manual', 1.0)",
            (exact_row["group_key"], exact_row["recommended_keep"]),
        )
        conn.commit()
        res_skip = quarantine.apply_quarantine(conn, mode="exact_only")
        assert res_skip["moved"] == 0
        assert fx["orig_exact"].is_file() and fx["dup_exact"].is_file()

        # Swap keeper manually and un-skip -> exact_only honors the manual keeper!
        swapped_keep = str(fx["dup_exact"].resolve())
        conn.execute(
            "UPDATE group_decisions SET status = 'approved', keep_path = ? WHERE group_key = ?",
            (swapped_keep, exact_row["group_key"]),
        )
        conn.commit()
        res_swap = quarantine.apply_quarantine(conn, mode="exact_only")
        assert res_swap["moved"] == 1
        assert fx["dup_exact"].is_file()
        assert not fx["orig_exact"].exists()
    finally:
        conn.close()


def test_keeper_swap_rechecks_phash_distance_against_new_keeper(tmp_path):
    """If A is close to B (dist 5) and A is close to C (dist 5) but B vs C is dist 10 (>7),
    swapping the keeper to B must NOT mark C for removal."""
    import json

    conn = open_db(tmp_path / "swap.sqlite")
    try:
        p_a = tmp_path / "a.jpg"
        p_b = tmp_path / "b.jpg"
        p_c = tmp_path / "c.jpg"
        for p in (p_a, p_b, p_c):
            p.write_bytes(b"img-bytes-12345")
        st_a, st_b, st_c = p_a.stat(), p_b.stat(), p_c.stat()

        # pHash hex values: A = 0x0, B = 0x001F (dist 5 from A), C = 0x03E0 (dist 5 from A, 10 from B)
        members = [
            {
                "id": 1,
                "path": str(p_a),
                "drive_label": "drive_a",
                "size_bytes": st_a.st_size,
                "mtime": st_a.st_mtime,
                "phash": "0000000000000000",
                "is_keep": True,
                "is_exact_remove": False,
            },
            {
                "id": 2,
                "path": str(p_b),
                "drive_label": "drive_a",
                "size_bytes": st_b.st_size,
                "mtime": st_b.st_mtime,
                "phash": "000000000000001f",
                "is_keep": False,
                "is_exact_remove": False,
            },
            {
                "id": 3,
                "path": str(p_c),
                "drive_label": "drive_a",
                "size_bytes": st_c.st_size,
                "mtime": st_c.st_mtime,
                "phash": "00000000000003e0",
                "is_keep": False,
                "is_exact_remove": False,
            },
        ]
        gkey = reportphase.compute_group_key([str(p_a), str(p_b), str(p_c)])
        conn.execute(
            "INSERT INTO report (group_id, group_key, match_type, file_count, size_bytes, "
            "wasted_bytes, min_distance, max_distance, cross_drive, recommended_keep, "
            "recommended_remove, all_paths, keeper_reasons_json, members_json) "
            "VALUES (1, ?, 'near', 3, 15, 30, 5, 5, 0, ?, ?, ?, '[]', ?)",
            (gkey, str(p_a), f"{p_b} | {p_c}", f"{p_a} | {p_b} | {p_c}", json.dumps(members)),
        )
        # User swaps keeper to B (dist to A = 5 <= 7, dist to C = 10 > 7).
        conn.execute(
            "INSERT INTO group_decisions (group_key, status, keep_path, strategy, updated_at) "
            "VALUES (?, 'approved', ?, 'manual', 1.0)",
            (gkey, str(p_b)),
        )
        conn.commit()

        plan = quarantine.plan_quarantine(conn, mode="approved")
        assert len(plan["groups"]) == 1
        assert plan["groups"][0]["keep_path"] == str(p_b)
        # Only A (dist 5) is removed; C (dist 10 > 7) is protected!
        assert plan["groups"][0]["remove_paths"] == [str(p_a)]
    finally:
        conn.close()


def test_locked_applied_log_csv_falls_back_without_aborting_apply(tmp_path, monkeypatch):
    """If applied_log.csv is locked (e.g. open in Excel), apply logs to fallback CSV and succeeds."""
    import builtins

    fx = _make_mixed_fixture(tmp_path)
    conn = fx["conn"]
    try:
        real_open = builtins.open

        def locked_manifest_open(file, mode="r", *args, **kwargs):
            if str(file).endswith("applied_log.csv") and "a" in mode:
                raise PermissionError("locked by Excel")
            return real_open(file, mode, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", locked_manifest_open)
        res = quarantine.apply_quarantine(conn, mode="exact_only")
        assert res["moved"] == 1
        assert res["errors"] == 0
        assert res["batch_id"] is not None
        assert res["manifest_warnings"]
        fallback = Path(res["quarantine_roots"][0]) / f"applied_log_batch_{res['batch_id']}.csv"
        assert fallback.is_file()
    finally:
        conn.close()


def test_undo_recovers_interrupted_moving_row_and_checks_size(tmp_path):
    """A crash leaving a row in status='moving' after the file moved is recovered by undo_batch."""
    conn = open_db(tmp_path / "crash.sqlite")
    try:
        src = tmp_path / "Photos" / "dup.jpg"
        q_root = tmp_path / "Photos" / "_duplicates_review"
        dest = q_root / "dup.jpg"
        q_root.mkdir(parents=True)
        payload = b"real-photo-bytes-1234567890"
        dest.write_bytes(payload)

        cur = conn.execute(
            "INSERT INTO quarantine_batches "
            "(created_at, quarantine_root, file_count, total_bytes, undone_at) "
            "VALUES ('2026-12-30T00:00:00+00:00', ?, 0, 0, NULL)",
            (str(q_root),),
        )
        batch_id = cur.lastrowid
        conn.execute(
            "INSERT INTO quarantine_moves "
            "(batch_id, group_key, source_path, dest_path, size_bytes, status, error) "
            "VALUES (?, 'g1', ?, ?, ?, 'moving', NULL)",
            (batch_id, str(src), str(dest), len(payload)),
        )
        conn.commit()

        undo_res = quarantine.undo_batch(conn, batch_id=batch_id)
        assert undo_res["restored"] == 1
        assert undo_res["fully_undone"] is True
        assert src.is_file() and src.read_bytes() == payload
        assert not dest.exists()

        # Size mismatch on an interrupted 'moving' row must NOT auto-restore (flags conflict).
        q_root.mkdir(parents=True, exist_ok=True)
        src2 = tmp_path / "Photos" / "other.jpg"
        dest2 = q_root / "other.jpg"
        dest2.write_bytes(b"different-size-content")
        cur2 = conn.execute(
            "INSERT INTO quarantine_batches "
            "(created_at, quarantine_root, file_count, total_bytes, undone_at) "
            "VALUES ('2026-12-30T00:00:01+00:00', ?, 0, 0, NULL)",
            (str(q_root),),
        )
        b2 = cur2.lastrowid
        conn.execute(
            "INSERT INTO quarantine_moves "
            "(batch_id, group_key, source_path, dest_path, size_bytes, status, error) "
            "VALUES (?, 'g2', ?, ?, 99999, 'moving', NULL)",
            (b2, str(src2), str(dest2)),
        )
        conn.commit()

        undo_res2 = quarantine.undo_batch(conn, batch_id=b2)
        assert undo_res2["restored"] == 0
        assert undo_res2["conflicts"] == 1
        assert undo_res2["fully_undone"] is False
        assert not src2.exists()
        assert dest2.is_file()

        # A second Undo retry MUST still refuse the size-mismatched file!
        undo_res2_retry = quarantine.undo_batch(conn, batch_id=b2)
        assert undo_res2_retry["restored"] == 0
        assert undo_res2_retry["conflicts"] == 1
        assert undo_res2_retry["size_mismatches"] == 1
        assert undo_res2_retry["fully_undone"] is False
        assert not src2.exists()
        assert dest2.is_file()
    finally:
        conn.close()


def test_undo_dry_run_unplugged_drive_and_zero_byte_tamper(tmp_path, capsys):
    """Regression tests for CLI --undo --dry-run, unplugged drive Undo, and 0-byte tamper guard."""
    fx = _make_mixed_fixture(tmp_path)
    conn = fx["conn"]
    try:
        res = quarantine.apply_quarantine(conn, mode="exact_only")
        assert res["moved"] == 1
        batch_id = res["batch_id"]
        q_dest = fx["drive_b"] / quarantine.QUARANTINE_DIR_NAME / "Camera Roll" / "exact_dup.jpg"
        assert q_dest.is_file()
        assert not fx["dup_exact"].exists()

        # 1. CLI `apply --undo --dry-run` MUST NOT move any files back!
        rc = cli.main(["apply", "--db", str(fx["db_path"]), "--undo", "--dry-run"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "would restore: 1" in out
        assert "no files were moved" in out.lower()
        assert q_dest.is_file()
        assert not fx["dup_exact"].exists()

        # 2. Unplugged drive Undo must refuse cleanly and NOT stamp undone_at!
        unplugged = tmp_path / "driveB_unplugged"
        fx["drive_b"].rename(unplugged)
        try:
            u_disc = quarantine.undo_batch(conn, batch_id=batch_id)
            assert u_disc["drive_disconnected"] is True
            assert u_disc["restored"] == 0
            assert u_disc["fully_undone"] is False
            row = conn.execute(
                "SELECT undone_at FROM quarantine_batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            assert row["undone_at"] is None
        finally:
            unplugged.rename(fx["drive_b"])

        # After reconnecting, Undo restores cleanly.
        u_ok = quarantine.undo_batch(conn, batch_id=batch_id)
        assert u_ok["restored"] == 1
        assert u_ok["fully_undone"] is True
        assert fx["dup_exact"].is_file()

        # 3. 0-byte move tampered to non-empty must be refused on Undo!
        q_root = tmp_path / "ZeroRoot" / quarantine.QUARANTINE_DIR_NAME
        q_root.mkdir(parents=True, exist_ok=True)
        z_src = tmp_path / "ZeroRoot" / "empty.jpg"
        z_dest = q_root / "empty.jpg"
        z_dest.write_bytes(b"MZ evil payload")
        cur = conn.execute(
            "INSERT INTO quarantine_batches "
            "(created_at, quarantine_root, file_count, total_bytes, undone_at) "
            "VALUES ('2026-12-31T00:00:00+00:00', ?, 1, 0, NULL)",
            (str(q_root),),
        )
        zb = cur.lastrowid
        conn.execute(
            "INSERT INTO quarantine_moves "
            "(batch_id, group_key, source_path, dest_path, size_bytes, status, error) "
            "VALUES (?, 'gzero', ?, ?, 0, 'moved', NULL)",
            (zb, str(z_src), str(z_dest)),
        )
        conn.commit()
        u_zero = quarantine.undo_batch(conn, batch_id=zb)
        assert u_zero["restored"] == 0
        assert u_zero["conflicts"] == 1
        assert u_zero["size_mismatches"] == 1
        assert not z_src.exists()
    finally:
        conn.close()
