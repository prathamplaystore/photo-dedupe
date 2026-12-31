"""HTTP API, security, thumbnail, Settings, and end-to-end tests for ui_server."""

from __future__ import annotations

import http.client
import io
import json
import os
import shutil
import time
from pathlib import Path

import pillow_heif
import pytest
from PIL import Image, ImageDraw

from photodedupe import cli, db, reportphase, thumbs, ui_server

pillow_heif.register_heif_opener()


def _request(
    port: int,
    method: str,
    path: str,
    *,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
    host_header: str | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        req_headers: dict[str, str] = {}
        if host_header is not None:
            req_headers["Host"] = host_header
        if headers:
            req_headers.update(headers)
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=payload, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, raw
    finally:
        conn.close()


def _make_rich_jpeg(
    path: Path,
    *,
    size: tuple[int, int] = (640, 480),
    seed: int = 1,
    quality: int = 92,
    exif_orientation: int | None = None,
    exif_datetime: str | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, (30 + (seed * 41) % 150, 50 + (seed * 29) % 150, 90))
    draw = ImageDraw.Draw(img)
    w, h = size
    pattern = seed % 3
    if pattern == 0:
        for i in range(0, w, max(16, w // 12)):
            draw.rectangle([i, 0, i + max(8, w // 24), h], fill=(235, 220, 180))
        draw.ellipse([w // 2, h // 8, w - w // 10, h // 2], fill=(25, 45, 95))
    elif pattern == 1:
        draw.rectangle([w // 10, h // 10, w // 2, h // 2], fill=(235, 190, 55))
        draw.ellipse([w // 3, h // 3, w - w // 10, h - h // 10], fill=(40, 145, 225))
        draw.polygon([(0, h), (w // 2, h // 6), (w, h)], outline=(255, 255, 255), width=4)
    else:
        for j in range(0, h, max(16, h // 10)):
            draw.rectangle([0, j, w, j + max(6, h // 24)], fill=(20, 30, 50))
        draw.polygon(
            [(w // 2, h // 10), (w - w // 8, h // 2), (w // 2, h - h // 10), (w // 8, h // 2)],
            fill=(245, 240, 230),
        )

    save_kwargs: dict = {"format": "JPEG", "quality": quality}
    if exif_orientation is not None or exif_datetime is not None:
        exif = img.getexif()
        if exif_orientation is not None:
            exif[274] = exif_orientation
        if exif_datetime is not None:
            exif[306] = exif_datetime
            exif[36867] = exif_datetime
        save_kwargs["exif"] = exif

    img.save(path, **save_kwargs)


def test_server_binds_strictly_to_loopback(tmp_path: Path) -> None:
    db_path = tmp_path / "dedupe.sqlite"
    with pytest.raises(ValueError, match="127.0.0.1"):
        ui_server.create_server(db_path, host="0.0.0.0", port=0)

    handle = ui_server.create_server(db_path, host="127.0.0.1", port=0)
    try:
        assert handle.host == "127.0.0.1"
        assert handle.port > 0
        assert handle.url.startswith(f"http://127.0.0.1:{handle.port}/?token=")
    finally:
        handle.close()


def test_security_host_cookie_and_csrf_guards(tmp_path: Path) -> None:
    db_path = tmp_path / "dedupe.sqlite"
    with ui_server.create_server(db_path) as handle:
        port = handle.port
        token = handle.token

        # 1. Unauthenticated GET /api/* -> 403.
        status, _, _ = _request(port, "GET", "/api/state")
        assert status == 403
        status, _, _ = _request(port, "GET", "/api/groups")
        assert status == 403
        status, _, _ = _request(port, "GET", "/api/thumb/1")
        assert status == 403

        # 2. Wrong token on GET / -> 403.
        status, _, _ = _request(port, "GET", "/?token=not-the-right-token")
        assert status == 403

        # 3. Valid GET /?token=<token> -> 200 + port-scoped HttpOnly; SameSite=Strict cookie
        #    with a distinct read-only secret + defense-in-depth security headers.
        status, headers, raw = _request(port, "GET", f"/?token={token}")
        assert status == 200
        assert b"<html" in raw.lower()
        assert headers.get("x-frame-options") == "DENY"
        assert headers.get("referrer-policy") == "no-referrer"
        assert "frame-ancestors 'none'" in (headers.get("content-security-policy") or "")
        set_cookie = headers.get("set-cookie", "")
        cookie_prefix = f"{ui_server.SESSION_COOKIE_NAME}_{port}="
        assert cookie_prefix in set_cookie
        assert "httponly" in set_cookie.lower()
        assert "samesite=strict" in set_cookie.lower()

        cookie_val = set_cookie.split(cookie_prefix, 1)[1].split(";", 1)[0]
        assert cookie_val != token
        cookie_header = {"Cookie": f"{cookie_prefix}{cookie_val}"}

        # 4. GET /api/* works with session cookie OR X-Session-Token header.
        status, _, raw = _request(port, "GET", "/api/state", headers=cookie_header)
        assert status == 200
        assert json.loads(raw)["counts"]["files"] == 0

        status, _, _ = _request(port, "GET", "/api/state", headers={"X-Session-Token": token})
        assert status == 200

        # 5. POST /api/* with Cookie ONLY or replaying cookie value as X-Session-Token -> 403.
        status, _, _ = _request(
            port,
            "POST",
            "/api/settings",
            body={"similarity_distance": 4},
            headers=cookie_header,
        )
        assert status == 403

        status, _, _ = _request(
            port,
            "POST",
            "/api/settings",
            body={"similarity_distance": 4},
            headers={"X-Session-Token": cookie_val},
        )
        assert status == 403

        status, _, _ = _request(
            port,
            "POST",
            "/api/quarantine/apply",
            body={},
            headers=cookie_header,
        )
        assert status == 403

        # Non-ASCII token returns clean 403 without dropping the connection.
        status, _, _ = _request(port, "GET", "/?token=%C3%A9")
        assert status == 403

        # 6. Wrong Host header (DNS rebinding) -> 403 on both GET and POST.
        status, _, _ = _request(
            port,
            "GET",
            "/api/state",
            headers={"X-Session-Token": token},
            host_header=f"evil.example:{port}",
        )
        assert status == 403

        status, _, _ = _request(
            port,
            "POST",
            "/api/settings",
            body={"similarity_distance": 4},
            headers={"X-Session-Token": token},
            host_header=f"192.168.1.99:{port}",
        )
        assert status == 403

        status, _, _ = _request(
            port,
            "GET",
            f"/?token={token}",
            host_header=f"attacker.local:{port}",
        )
        assert status == 403


def test_thumbnails_exif_portrait_heic_video_corrupt_and_disk_cache(tmp_path: Path) -> None:
    db_path = tmp_path / "dedupe.sqlite"
    media = tmp_path / "media"
    media.mkdir()

    # Landscape 800x400 with EXIF orientation=6 (rotate 90 CW -> upright portrait width < height).
    portrait_jpg = media / "portrait.jpg"
    _make_rich_jpeg(portrait_jpg, size=(800, 400), seed=2, exif_orientation=6)

    # Synthetic HEIC image via pillow-heif.
    heic_path = media / "iphone.heic"
    heic_img = Image.new("RGB", (600, 300), (80, 140, 210))
    heic_img.save(heic_path, format="HEIF")

    # Video placeholder (no ffmpeg required).
    video_path = media / "clip.mp4"
    video_path.write_bytes(b"\x00\x00\x00\x18ftypmp42")

    # Corrupt image.
    corrupt_path = media / "broken.jpg"
    corrupt_path.write_bytes(b"corrupt-jpeg-payload")

    # Missing file.
    missing_path = media / "gone.jpg"

    conn = db.open_db(db_path)
    try:
        rows = []
        for p in (portrait_jpg, heic_path, video_path, corrupt_path, missing_path):
            st = p.stat() if p.exists() else None
            cur = conn.execute(
                "INSERT INTO files (drive_label, path, size_bytes, mtime, ext, status) "
                "VALUES (?, ?, ?, ?, ?, 'scanned')",
                (
                    "drive_a",
                    str(p),
                    st.st_size if st else 123,
                    st.st_mtime if st else 1000.0,
                    p.suffix.lower(),
                ),
            )
            rows.append(cur.lastrowid)
        conn.commit()
    finally:
        conn.close()

    portrait_id, heic_id, video_id, corrupt_id, missing_id = rows

    with ui_server.create_server(db_path) as handle:
        auth = {"X-Session-Token": handle.token}

        # 1. EXIF-rotated portrait JPEG renders upright (width < height) and caches to disk.
        status, headers, raw = _request(
            handle.port, "GET", f"/api/thumb/{portrait_id}", headers=auth
        )
        assert status == 200
        assert headers["content-type"] == "image/jpeg"
        with Image.open(io.BytesIO(raw)) as thumb_im:
            w, h = thumb_im.size
            assert w < h, f"expected upright portrait thumbnail, got {w}x{h}"
            assert max(w, h) <= thumbs.DEFAULT_MAX_DIM

        cache_dir = thumbs.default_cache_dir(db_path)
        cached_files = list(cache_dir.glob("*.jpg"))
        assert len(cached_files) == 1

        # Remove source file and verify cache hit still returns the cached JPEG!
        portrait_jpg.unlink()
        status2, headers2, raw2 = _request(
            handle.port, "GET", f"/api/thumb/{portrait_id}", headers=auth
        )
        assert status2 == 200
        assert headers2["content-type"] == "image/jpeg"
        assert raw2 == raw

        # 2. Synthetic .heic decodes natively to JPEG thumbnail.
        status, headers, raw = _request(handle.port, "GET", f"/api/thumb/{heic_id}", headers=auth)
        assert status == 200
        assert headers["content-type"] == "image/jpeg"
        with Image.open(io.BytesIO(raw)) as heic_thumb:
            assert heic_thumb.size == (480, 240)

        # 3. Video returns clean inline SVG placeholder.
        status, headers, raw = _request(handle.port, "GET", f"/api/thumb/{video_id}", headers=auth)
        assert status == 200
        assert headers["content-type"] == "image/svg+xml"
        assert b"Video" in raw

        # 4. Corrupt & missing images return clean placeholder without crashing.
        for bad_id in (corrupt_id, missing_id):
            status, headers, raw = _request(
                handle.port, "GET", f"/api/thumb/{bad_id}", headers=auth
            )
            assert status == 200
            assert headers["content-type"] == "image/svg+xml"
            assert b"Preview unavailable" in raw

        # 5. Unknown file ID and path traversal return 404.
        status, _, _ = _request(handle.port, "GET", "/api/thumb/999999", headers=auth)
        assert status == 404
        status, _, _ = _request(handle.port, "GET", "/api/thumb/../../etc/passwd", headers=auth)
        assert status == 404


def test_settings_persists_regroups_and_reverts_changed_group_approvals(tmp_path: Path) -> None:
    db_path = tmp_path / "dedupe.sqlite"
    photos = tmp_path / "photos"
    photos.mkdir()

    # Deterministic pHashes:
    #   A = 0x0000000000000000
    #   B = 0x0000000000000003 (distance 2 from A)
    #   C = 0x000000000000003f (distance 6 from A)
    # At similarity_distance=7: [A, B, C] form 1 group.
    # At similarity_distance=4: only [A, B] form 1 group -> group_key changes!
    paths = [photos / "a.jpg", photos / "b.jpg", photos / "c.jpg"]
    phashes = ["0000000000000000", "0000000000000003", "000000000000003f"]
    sizes = [4_000_000, 1_500_000, 200_000]

    conn = db.open_db(db_path)
    try:
        for p, ph, sz in zip(paths, phashes, sizes, strict=True):
            conn.execute(
                "INSERT INTO files (drive_label, path, size_bytes, mtime, ext, quick_hash, "
                "full_hash, exif_checked, phash, status) "
                "VALUES ('drive_a', ?, ?, 1700000000.0, '.jpg', ?, ?, 1, ?, 'phash_done')",
                (str(p), sz, f"qh-{p.name}", f"fh-{p.name}", ph),
            )
        rows = reportphase.build_report(conn, max_distance=7)
        reportphase.save_to_db(conn, rows)
    finally:
        conn.close()

    with ui_server.create_server(db_path) as handle:
        auth = {"X-Session-Token": handle.token}

        # Confirm initial group has all 3 files and approve it.
        status, _, raw = _request(handle.port, "GET", "/api/groups", headers=auth)
        assert status == 200
        groups = json.loads(raw)["groups"]
        assert len(groups) == 1
        assert groups[0]["file_count"] == 3
        old_key = groups[0]["group_key"]

        status, _, _ = _request(
            handle.port,
            "POST",
            f"/api/groups/{old_key}/decision",
            body={"status": "approved"},
            headers=auth,
        )
        assert status == 200

        status, _, raw = _request(handle.port, "GET", "/api/groups", headers=auth)
        assert json.loads(raw)["groups"][0]["decision_status"] == "approved"

        # Invalid settings values must return 400.
        status, _, _ = _request(
            handle.port,
            "POST",
            "/api/settings",
            body={"similarity_distance": 5},
            headers=auth,
        )
        assert status == 400
        status, _, _ = _request(
            handle.port,
            "POST",
            "/api/settings",
            body={"workers": 3},
            headers=auth,
        )
        assert status == 400

        # Change similarity_distance from 7 -> 4: persists & re-groups immediately.
        status, _, raw = _request(
            handle.port,
            "POST",
            "/api/settings",
            body={"similarity_distance": 4, "workers": 4},
            headers=auth,
        )
        assert status == 200
        res = json.loads(raw)
        assert res["regrouped"] is True
        assert res["settings"]["similarity_distance"] == 4
        assert res["settings"]["workers"] == 4

        status, _, raw = _request(handle.port, "GET", "/api/settings", headers=auth)
        assert json.loads(raw)["similarity_distance"] == 4

        # New group has 2 files, different group_key, and reverted to 'pending'!
        status, _, raw = _request(handle.port, "GET", "/api/groups", headers=auth)
        new_groups = json.loads(raw)["groups"]
        assert len(new_groups) == 1
        assert new_groups[0]["file_count"] == 2
        assert new_groups[0]["group_key"] != old_key
        assert new_groups[0]["decision_status"] == "pending"


def test_full_api_roundtrip_scan_bulk_exact_folded_into_near_apply_and_undo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "dedupe.sqlite"
    root = tmp_path / "PhotosDrive"

    # 1. Pure exact duplicate pair.
    beach_orig = root / "Albums" / "Beach" / "beach.jpg"
    beach_dup = root / "Downloads" / "beach_copy.jpg"
    _make_rich_jpeg(beach_orig, size=(420, 320), seed=3, exif_datetime="2024:06:10 14:20:00")
    beach_dup.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(beach_orig, beach_dup)

    # 2. Exact-folded-into-near trio:
    #    - High-res original with EXIF
    #    - Smaller recompressed WhatsApp copy (stripped EXIF)
    #    - Byte-identical copy of the WhatsApp file (absorbed into the near group!)
    trip_orig = root / "Albums" / "Trip" / "mountain.jpg"
    trip_wa_1 = root / "WhatsApp Images" / "IMG-WA001.jpg"
    trip_wa_2 = root / "Downloads" / "IMG-WA001_fwd.jpg"
    _make_rich_jpeg(
        trip_orig, size=(1800, 1350), seed=10, quality=98, exif_datetime="2024:07:01 10:00:00"
    )
    trip_wa_1.parent.mkdir(parents=True, exist_ok=True)
    trip_wa_2.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(trip_orig) as im:
        # Keep >= 30 KB so keep_smaller treats it as a real photo, not a tiny cache thumb.
        im.resize((1200, 900), Image.Resampling.LANCZOS).save(
            trip_wa_1, format="JPEG", quality=90, subsampling=0
        )
    assert 30_000 <= trip_wa_1.stat().st_size < trip_orig.stat().st_size
    shutil.copy2(trip_wa_1, trip_wa_2)

    all_five = [beach_orig, beach_dup, trip_orig, trip_wa_1, trip_wa_2]

    opened_folders: list[str] = []
    monkeypatch.setattr(ui_server, "_open_folder_in_os", lambda p: opened_folders.append(p))

    with ui_server.create_server(db_path) as handle:
        port = handle.port
        auth = {"X-Session-Token": handle.token}

        # Start scan via API.
        status, _, raw = _request(
            port,
            "POST",
            "/api/scan/start",
            body={"drives": [{"label": "drive_a", "path": str(root)}]},
            headers=auth,
        )
        assert status == 200

        # Poll /api/scan/status until completed.
        deadline = time.monotonic() + 20.0
        scan_status = None
        while time.monotonic() < deadline:
            status, _, raw = _request(port, "GET", "/api/scan/status", headers=auth)
            assert status == 200
            scan_status = json.loads(raw)
            if scan_status["state"] in ("completed", "error", "disconnected"):
                break
            time.sleep(0.05)
        assert scan_status is not None and scan_status["state"] == "completed"

        # Check /api/state counts.
        status, _, raw = _request(port, "GET", "/api/state", headers=auth)
        assert status == 200
        state = json.loads(raw)
        assert state["counts"]["files"] == 5
        assert state["counts"]["exact_groups"] == 1
        assert state["counts"]["similar_groups"] == 1
        assert state["counts"]["pending_groups"] == 2

        # Check /api/groups filtering & exact-folded-into-near metadata.
        status, _, raw = _request(port, "GET", "/api/groups?filter=similar", headers=auth)
        assert status == 200
        sim_groups = json.loads(raw)["groups"]
        assert len(sim_groups) == 1
        assert sim_groups[0]["file_count"] == 3
        assert sim_groups[0]["has_exact_subcopies"] is True
        assert sim_groups[0]["recommended_keep"] == os.path.abspath(str(trip_orig))

        # Bulk approve exact copies.
        status, _, raw = _request(
            port,
            "POST",
            "/api/groups/bulk",
            body={"match_type": "exact", "action": "approve"},
            headers=auth,
        )
        assert status == 200
        exact_bulk = json.loads(raw)
        assert exact_bulk["approved_groups"] == 1
        assert exact_bulk["exact_subcopies_in_similar"] == 1

        # Similar bulk WITHOUT confirmed: true MUST fail with 400.
        status, _, _ = _request(
            port,
            "POST",
            "/api/groups/bulk",
            body={"match_type": "similar", "strategy": "keep_smaller"},
            headers=auth,
        )
        assert status == 400

        # Live preview endpoints return exact real DB numbers for both strategies.
        status, _, raw = _request(
            port, "GET", "/api/groups/bulk-preview?strategy=keep_smaller", headers=auth
        )
        assert status == 200
        smaller_prev = json.loads(raw)
        assert smaller_prev["group_count"] == 1
        assert smaller_prev["kept_count"] == 1
        assert smaller_prev["quarantine_count"] == 2
        assert smaller_prev["kept_bytes"] == trip_wa_1.stat().st_size

        status, _, raw = _request(
            port,
            "POST",
            "/api/groups/bulk",
            body={"match_type": "similar", "action": "preview", "strategy": "keep_original"},
            headers=auth,
        )
        assert status == 200
        orig_prev = json.loads(raw)
        assert orig_prev["kept_bytes"] == trip_orig.stat().st_size
        assert orig_prev["quarantine_bytes"] == trip_wa_1.stat().st_size + trip_wa_2.stat().st_size

        # Apply bulk keep_smaller with confirmed: true and verify keeper is smaller WA copy.
        status, _, _ = _request(
            port,
            "POST",
            "/api/groups/bulk",
            body={"match_type": "similar", "strategy": "keep_smaller", "confirmed": True},
            headers=auth,
        )
        assert status == 200
        status, _, raw = _request(port, "GET", "/api/groups?filter=similar", headers=auth)
        sim_after_smaller = json.loads(raw)["groups"][0]
        assert sim_after_smaller["decision_status"] == "approved"
        assert sim_after_smaller["selected_keep"] in {
            os.path.abspath(str(trip_wa_1)),
            os.path.abspath(str(trip_wa_2)),
        }

        # Switch to bulk keep_original with confirmed: true and verify keeper is mountain.jpg.
        status, _, _ = _request(
            port,
            "POST",
            "/api/groups/bulk",
            body={"match_type": "similar", "strategy": "keep_original", "confirmed": True},
            headers=auth,
        )
        assert status == 200

        # Review quarantine plan.
        status, _, raw = _request(port, "GET", "/api/quarantine/plan", headers=auth)
        assert status == 200
        plan = json.loads(raw)
        assert plan["similar_strategy"] == "keep_original"
        assert plan["total_files"] == 3
        assert len(plan["quarantine_roots"]) == 1

        # Apply quarantine.
        status, _, raw = _request(port, "POST", "/api/quarantine/apply", body={}, headers=auth)
        assert status == 200
        apply_res = json.loads(raw)
        assert apply_res["moved"] == 3
        batch_id = apply_res["batch_id"]
        assert batch_id is not None

        # Originals stayed intact; extras moved to _duplicates_review.
        assert beach_orig.is_file()
        assert trip_orig.is_file()
        assert not beach_dup.exists()
        assert not trip_wa_1.exists()
        assert not trip_wa_2.exists()
        q_root = root / "_duplicates_review"
        assert q_root.is_dir()

        # Open quarantine folder by batch_id ONLY (raw path ignored).
        status, _, raw = _request(
            port,
            "POST",
            "/api/open-folder",
            body={"batch_id": batch_id, "path": "C:\\Windows"},
            headers=auth,
        )
        assert status == 200
        assert opened_folders == [str(q_root.resolve())]

        # Undo quarantine restores every single file back to its exact original path.
        status, _, raw = _request(port, "POST", "/api/quarantine/undo", body={}, headers=auth)
        assert status == 200
        undo_res = json.loads(raw)
        assert undo_res["restored"] == 3
        assert undo_res["fully_undone"] is True

        for f in all_five:
            assert f.is_file(), f"expected restored file at {f}"


def test_pick_folder_shutdown_and_cli_ui_subcommand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "dedupe.sqlite"
    monkeypatch.setattr(
        ui_server,
        "pick_folder_native",
        lambda: {"path": str(tmp_path), "cancelled": False, "unsupported": False},
    )

    handle = ui_server.create_server(db_path)
    handle.start_in_thread()
    try:
        auth = {"X-Session-Token": handle.token}
        status, _, raw = _request(handle.port, "POST", "/api/pick-folder", body={}, headers=auth)
        assert status == 200
        assert json.loads(raw)["path"] == str(tmp_path)

        status, _, raw = _request(handle.port, "POST", "/api/shutdown", body={}, headers=auth)
        assert status == 200
        assert json.loads(raw)["ok"] is True
        if handle._thread is not None:
            handle._thread.join(timeout=5.0)
            assert not handle._thread.is_alive()
    finally:
        handle.close()

    # Verify CLI `ui` subcommand argument parsing.
    parser = cli.build_parser()
    args = parser.parse_args(["ui", "--db", str(db_path), "--port", "0", "--no-browser"])
    assert args.command == "ui"
    assert args.no_browser is True
    assert args.pick_folder is False

    pick_args = parser.parse_args(["ui", "--pick-folder"])
    assert pick_args.pick_folder is True


def test_ui_assets_served_offline_and_match_voice_rules(tmp_path: Path) -> None:
    db_path = tmp_path / "dedupe.sqlite"
    assets_root = ui_server.assets_dir()
    assert (assets_root / "index.html").is_file()
    assert (assets_root / "styles.css").is_file()
    assert (assets_root / "app.js").is_file()

    # Zero external URLs anywhere in UI assets (100% offline).
    for asset_name in ("index.html", "styles.css", "app.js"):
        content = (assets_root / asset_name).read_text(encoding="utf-8")
        assert "http://" not in content.lower(), f"external http:// URL in {asset_name}"
        assert "https://" not in content.lower(), f"external https:// URL in {asset_name}"

    # Main 4-step wizard outside #settings-drawer has zero banned technical jargon.
    html = (assets_root / "index.html").read_text(encoding="utf-8")
    main_wizard_html = html.split('id="settings-drawer"')[0]
    for banned in ("SHA-256", "pHash", "Hamming", "SQLite", "EXIF"):
        assert banned not in main_wizard_html, f"banned jargon {banned!r} in main wizard"

    assert "Near-duplicate matching covers photos; videos are matched byte-for-byte." in html
    assert "Keep all originals" in html
    assert "Keep all smaller / compressed copies" in html
    assert 'id="confirm-modal"' in html
    assert 'id="settings-drawer"' in html
    # Technical Hamming explanation lives only inside the tucked-away Settings drawer.
    settings_html = html.split('id="settings-drawer"')[1]
    assert "Hamming distance" in settings_html

    # Verify HTTP serving of index + CSS + JS with meta token injection.
    with ui_server.create_server(db_path) as handle:
        status, headers, raw = _request(handle.port, "GET", f"/?token={handle.token}")
        assert status == 200
        assert "text/html" in headers.get("content-type", "")
        text = raw.decode("utf-8")
        assert f'content="{handle.token}"' in text
        assert "/assets/styles.css" in text
        assert "/assets/app.js" in text

        status, headers, css_raw = _request(handle.port, "GET", "/assets/styles.css")
        assert status == 200
        assert "text/css" in headers.get("content-type", "")
        assert "#F3F5F8" in css_raw.decode("utf-8")
        assert "#111827" in css_raw.decode("utf-8")

        status, headers, js_raw = _request(handle.port, "GET", "/assets/app.js")
        assert status == 200
        assert "javascript" in headers.get("content-type", "")
        assert "X-Session-Token" in js_raw.decode("utf-8")

        # Directory traversal on /assets/ must be rejected.
        status, _, _ = _request(handle.port, "GET", "/assets/..%2Fcli.py")
        assert status in (403, 404)

    # Verify pyproject.toml declares ui_assets/* in package-data.
    pyproject = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert "[tool.setuptools.package-data]" in pyproject
    assert "ui_assets/*" in pyproject


def test_ui_launcher_handles_none_stdio_and_smoke_test(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    from photodedupe import ui_launcher

    orig_out, orig_err = sys.stdout, sys.stderr
    try:
        monkeypatch.setattr(sys, "stdout", None)
        monkeypatch.setattr(sys, "stderr", None)
        ui_launcher.guard_stdio()
        assert sys.stdout is not None
        assert sys.stderr is not None
        # Ensure writes succeed without crashing under --windowed.
        print("windowed-safe-write")
        sys.stdout.close()
        sys.stderr.close()
    finally:
        monkeypatch.setattr(sys, "stdout", orig_out)
        monkeypatch.setattr(sys, "stderr", orig_err)

    db_default = ui_launcher.default_db_path()
    assert db_default.name == "dedupe.sqlite"
    assert db_default.parent.is_dir()

    # Run the built-in HEIC + localhost UI smoke test directly.
    assert ui_launcher.main(["--smoke-test"]) == 0


def test_check_regressions_folder_switch_paused_apply_skip_bulk_and_ui_tweaks(
    tmp_path: Path,
) -> None:
    """Verify fixes for folder switching, paused apply 409, skipped exact bulk, and UI tweaks."""
    db_path = tmp_path / "dedupe.sqlite"
    folder_a = tmp_path / "FolderA"
    folder_b = tmp_path / "FolderB"

    a1 = folder_a / "a1.jpg"
    a2 = folder_a / "a2.jpg"
    _make_rich_jpeg(a1, size=(320, 240), seed=0)
    shutil.copy2(a1, a2)

    b1 = folder_b / "b1.jpg"
    b2 = folder_b / "b2.jpg"
    _make_rich_jpeg(b1, size=(320, 240), seed=2)
    shutil.copy2(b1, b2)

    with ui_server.create_server(db_path) as handle:
        port = handle.port
        auth = {"X-Session-Token": handle.token}

        # 1. Scan FolderA + FolderB, then switch to FolderB only -> FolderA must be pruned!
        status, _, _ = _request(
            port,
            "POST",
            "/api/scan/start",
            body={
                "drives": [
                    {"label": "drive_a", "path": str(folder_a)},
                    {"label": "drive_b", "path": str(folder_b)},
                ]
            },
            headers=auth,
        )
        assert status == 200
        assert handle.runner.wait(timeout=15.0)

        status, _, _ = _request(
            port,
            "POST",
            "/api/scan/start",
            body={"drives": [{"label": "drive_a", "path": str(folder_b)}]},
            headers=auth,
        )
        assert status == 200
        assert handle.runner.wait(timeout=15.0)

        status, _, raw = _request(port, "GET", "/api/state", headers=auth)
        assert status == 200
        st = json.loads(raw)
        assert st["counts"]["files"] == 2
        assert len(st["scan_roots"]) == 1
        assert st["scan_roots"][0]["path"] == str(folder_b.resolve())

        # 2. Skip exact group, then run bulk exact approve -> skipped group MUST stay skipped!
        status, _, raw = _request(port, "GET", "/api/groups?filter=exact", headers=auth)
        gkey = json.loads(raw)["groups"][0]["group_key"]
        status, _, _ = _request(
            port,
            "POST",
            f"/api/groups/{gkey}/decision",
            body={"status": "skipped"},
            headers=auth,
        )
        assert status == 200

        status, _, raw = _request(
            port,
            "POST",
            "/api/groups/bulk",
            body={"match_type": "exact", "action": "approve"},
            headers=auth,
        )
        assert status == 200
        assert json.loads(raw)["approved_groups"] == 0

        # 3. Apply and undo must return 409 Conflict when runner is paused/disconnected!
        missing = tmp_path / "UnpluggedDrive"
        status, _, _ = _request(
            port,
            "POST",
            "/api/scan/start",
            body={"drives": [{"label": "drive_a", "path": str(missing)}]},
            headers=auth,
        )
        assert status == 200
        status, _, _ = _request(port, "POST", "/api/quarantine/apply", body={}, headers=auth)
        assert status == 409
        status, _, _ = _request(port, "POST", "/api/quarantine/undo", body={}, headers=auth)
        assert status == 409

    # 4. Verify UI tweaks & pagination/undo hooks in ui_assets.
    assets = ui_server.assets_dir()
    html = (assets / "index.html").read_text(encoding="utf-8")
    js = (assets / "app.js").read_text(encoding="utf-8")
    css = (assets / "styles.css").read_text(encoding="utf-8")
    assert "Finalize →" in html
    assert "btn-soft-primary" in html and ".btn-soft-primary" in css
    assert 'id="quarantine-pref-confirm"' not in html
    assert 'id="last-batch-banner"' in html
    assert "activeUndoBatch" in js
    assert "jumpToGroupIndex" in js
    assert 'id="add-folder-btn"' in html
    assert "+ Add another folder or drive" in html


def test_bulk_similar_preserves_manual_keepers_and_three_folder_scan_works(
    tmp_path: Path,
) -> None:
    """Verify (1) 3-folder scans work end-to-end, (2) bulk similar preserves hand-picked
    manual keepers, and (3) /api/state surfaces an interrupted 'moving' batch for Undo."""
    db_path = tmp_path / "three.sqlite"
    f1 = tmp_path / "DriveOne"
    f2 = tmp_path / "DriveTwo"
    f3 = tmp_path / "DriveThree"

    orig = f1 / "Albums" / "trip.jpg"
    wa = f2 / "WhatsApp Images" / "IMG-WA001.jpg"
    third_copy = f3 / "Backup" / "trip_copy.jpg"
    _make_rich_jpeg(
        orig, size=(1600, 1200), seed=10, quality=98, exif_datetime="2024:07:01 10:00:00"
    )
    wa.parent.mkdir(parents=True, exist_ok=True)
    third_copy.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(orig) as im:
        im.resize((1000, 750), Image.Resampling.LANCZOS).save(
            wa, format="JPEG", quality=90, subsampling=0
        )
    shutil.copy2(orig, third_copy)

    with ui_server.create_server(db_path) as handle:
        port = handle.port
        auth = {"X-Session-Token": handle.token}

        # Scan 3 folders in one go.
        status, _, _ = _request(
            port,
            "POST",
            "/api/scan/start",
            body={
                "drives": [
                    {"label": "drive_a", "path": str(f1)},
                    {"label": "drive_b", "path": str(f2)},
                    {"label": "drive_c", "path": str(f3)},
                ]
            },
            headers=auth,
        )
        assert status == 200
        assert handle.runner.wait(timeout=20.0)

        status, _, raw = _request(port, "GET", "/api/state", headers=auth)
        assert status == 200
        st = json.loads(raw)
        assert len(st["scan_roots"]) == 3
        assert st["counts"]["files"] == 3
        assert st["counts"]["similar_groups"] == 1

        # Hand-pick third_copy as keeper via manual decision.
        status, _, raw = _request(port, "GET", "/api/groups?filter=similar", headers=auth)
        g = json.loads(raw)["groups"][0]
        gkey = g["group_key"]
        hand_picked = str(third_copy.resolve())
        status, _, _ = _request(
            port,
            "POST",
            f"/api/groups/{gkey}/decision",
            body={"status": "approved", "keep_path": hand_picked},
            headers=auth,
        )
        assert status == 200

        # Bulk preview + bulk confirm must preserve the hand-picked manual keeper!
        status, _, raw = _request(
            port,
            "POST",
            "/api/groups/bulk",
            body={"match_type": "similar", "action": "preview", "strategy": "keep_smaller"},
            headers=auth,
        )
        assert status == 200
        prev = json.loads(raw)
        assert prev["manual_preserved"] == 1
        assert prev["group_count"] == 0

        status, _, raw = _request(
            port,
            "POST",
            "/api/groups/bulk",
            body={"match_type": "similar", "strategy": "keep_smaller", "confirmed": True},
            headers=auth,
        )
        assert status == 200
        assert json.loads(raw)["manual_preserved"] == 1

        status, _, raw = _request(port, "GET", "/api/groups?filter=similar", headers=auth)
        assert json.loads(raw)["groups"][0]["selected_keep"] == hand_picked

        # Insert an interrupted 'moving' batch (file_count=0) and verify /api/state surfaces it!
        conn = db.connect(db_path)
        try:
            cur = conn.execute(
                "INSERT INTO quarantine_batches "
                "(created_at, quarantine_root, file_count, total_bytes, undone_at) "
                "VALUES ('2026-12-30T00:00:00+00:00', ?, 0, 0, NULL)",
                (str(f1 / "_duplicates_review"),),
            )
            bid = cur.lastrowid
            conn.execute(
                "INSERT INTO quarantine_moves "
                "(batch_id, group_key, source_path, dest_path, size_bytes, status, error) "
                "VALUES (?, ?, ?, ?, 1234, 'moving', NULL)",
                (bid, gkey, str(orig), str(f1 / "_duplicates_review" / "trip.jpg")),
            )
            conn.commit()
        finally:
            conn.close()

        status, _, raw = _request(port, "GET", "/api/state", headers=auth)
        assert status == 200
        lb = json.loads(raw)["last_batch"]
        assert lb is not None
        assert lb["batch_id"] == bid
        assert lb["file_count"] == 1


def test_keeper_swap_updates_reasons_and_unplugged_undo_returns_409(tmp_path: Path) -> None:
    db_path = tmp_path / "dedupe.sqlite"
    drive = tmp_path / "ExternalDrive"
    orig = drive / "Album" / "sunset.jpg"
    wa = drive / "WhatsApp Images" / "IMG-WA01.jpg"
    _make_rich_jpeg(orig, size=(900, 600), seed=1, quality=94, exif_datetime="2024:08:01 10:00:00")
    # Small (~12 KB) compressed WhatsApp copy: must still be picked under keep_smaller!
    with Image.open(orig) as im:
        wa.parent.mkdir(parents=True, exist_ok=True)
        im.resize((450, 300), Image.Resampling.LANCZOS).save(wa, "JPEG", quality=45)
    assert 4_096 < wa.stat().st_size < 30_000

    with ui_server.create_server(db_path) as handle:
        port = handle.port
        auth = {"X-Session-Token": handle.token}

        # Quoted path (Windows Explorer "Copy as path") works seamlessly.
        status, _, _ = _request(
            port,
            "POST",
            "/api/scan/start",
            body={"drives": [{"label": "drive_a", "path": f'"{drive}"'}]},
            headers=auth,
        )
        assert status == 200
        assert handle.runner.wait(timeout=15.0)

        # keep_smaller must genuinely pick the ~12 KB WhatsApp copy.
        status, _, raw = _request(
            port,
            "POST",
            "/api/groups/bulk",
            body={"match_type": "similar", "strategy": "keep_smaller", "confirmed": True},
            headers=auth,
        )
        assert status == 200
        status, _, raw = _request(port, "GET", "/api/groups?filter=similar", headers=auth)
        grp = json.loads(raw)["groups"][0]
        assert grp["selected_keep"] == str(wa.resolve())
        assert "Smaller copy to save space" in grp["keeper_reasons"]

        # Manual keeper swap updates keeper_reasons instead of showing stale reasons.
        status, _, _ = _request(
            port,
            "POST",
            f"/api/groups/{grp['group_key']}/decision",
            body={"status": "approved", "keep_path": str(wa.resolve())},
            headers=auth,
        )
        assert status == 200
        status, _, raw = _request(port, "GET", "/api/groups?filter=similar", headers=auth)
        grp2 = json.loads(raw)["groups"][0]
        assert grp2["keeper_reasons"] == ["Hand-picked by you to keep"]

        # Apply quarantine -> plan drops to 0 copies -> simulate unplugged drive -> Undo returns 409!
        status, _, raw = _request(port, "POST", "/api/quarantine/apply", body={}, headers=auth)
        assert status == 200
        apply_res = json.loads(raw)
        assert apply_res["moved"] == 1
        batch_id = apply_res["batch_id"]

        status, _, raw = _request(port, "GET", "/api/quarantine/plan", headers=auth)
        assert json.loads(raw)["total_files"] == 0

        unplugged = tmp_path / "ExternalDrive_unplugged"
        drive.rename(unplugged)
        try:
            status, _, raw = _request(
                port,
                "POST",
                "/api/quarantine/undo",
                body={"batch_id": batch_id},
                headers=auth,
            )
            assert status == 409
            body_err = json.loads(raw)
            assert body_err["drive_disconnected"] is True
            assert body_err["restored"] == 0

            # Batch must STILL be offered in /api/state!
            status, _, raw = _request(port, "GET", "/api/state", headers=auth)
            assert json.loads(raw)["last_batch"]["batch_id"] == batch_id
        finally:
            unplugged.rename(drive)

        # After reconnecting drive, Undo restores the file cleanly!
        status, _, raw = _request(
            port,
            "POST",
            "/api/quarantine/undo",
            body={"batch_id": batch_id},
            headers=auth,
        )
        assert status == 200
        undo_res = json.loads(raw)
        assert undo_res["restored"] == 1
        assert undo_res["fully_undone"] is True
        assert orig.is_file()


def test_phones_endpoint_and_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert ui_server._classify_phone_kind("Apple iPhone", "USB\\VID_05AC&PID_12A8") == "iphone"
    assert ui_server._classify_phone_kind("Galaxy S24 Ultra", "USB\\VID_04E8") == "android"

    monkeypatch.setattr(
        ui_server,
        "detect_connected_phones",
        lambda: [{"name": "Galaxy S24 Ultra", "kind": "android"}],
    )
    db_path = tmp_path / "dedupe.sqlite"
    with ui_server.create_server(db_path) as handle:
        port = handle.port
        # Must require auth just like all /api/* routes.
        status, _, _ = _request(port, "GET", "/api/phones")
        assert status == 403

        status, _, raw = _request(
            port, "GET", "/api/phones", headers={"X-Session-Token": handle.token}
        )
        assert status == 200
        assert json.loads(raw) == {"phones": [{"name": "Galaxy S24 Ultra", "kind": "android"}]}
