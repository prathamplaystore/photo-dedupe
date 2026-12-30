"""Frozen-app desktop entry point for Mac and Windows bundles.

Handles ``--windowed`` runs where ``sys.stdout`` / ``sys.stderr`` are ``None``,
chooses a writable per-user database path inside the OS application-data
folder, supports the ``--pick-folder`` subprocess helper on Windows, and
exposes ``--smoke-test`` for CI verification of frozen ``.heic`` decoding.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import sys
import tempfile
from pathlib import Path

from photodedupe import imaging, thumbs, ui_server
from photodedupe.logconfig import setup_logging


def guard_stdio() -> None:
    """Ensure ``sys.stdout`` and ``sys.stderr`` are writable streams under ``--windowed``."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115


def default_db_path() -> Path:
    """Return the per-user default SQLite path for packaged desktop launches."""
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        folder = base / "photodedupe"
    elif sys.platform == "darwin":
        folder = Path.home() / "Library" / "Application Support" / "photodedupe"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
        folder = base / "photodedupe"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "dedupe.sqlite"


def run_smoke_test() -> int:
    """Verify frozen `.heic` decoding, thumbnail generation, and localhost UI serving."""
    from PIL import Image

    _ = imaging  # ensure HEIF opener is registered
    with tempfile.TemporaryDirectory(prefix="photodedupe-smoke-") as tmp:
        tmp_path = Path(tmp)
        heic_path = tmp_path / "sample.heic"
        img = Image.new("RGB", (128, 96), (40, 120, 210))
        img.save(heic_path, format="HEIF")

        # Verify decoding the written HEIC into a JPEG thumbnail.
        cache_dir = tmp_path / "thumbs"
        st = heic_path.stat()
        thumb_bytes, ctype = thumbs.get_thumbnail(
            str(heic_path), 1, st.st_size, st.st_mtime, cache_dir
        )
        if ctype != "image/jpeg" or not thumb_bytes.startswith(b"\xff\xd8"):
            print("smoke-test failed: HEIC thumbnail did not return valid JPEG", file=sys.stderr)
            return 1

        # Verify UI assets + localhost API state endpoint.
        db_path = tmp_path / "smoke.sqlite"
        with ui_server.create_server(db_path, port=0, open_browser=False) as handle:
            conn = http.client.HTTPConnection("127.0.0.1", handle.port, timeout=10)
            try:
                conn.request("GET", f"/?token={handle.token}")
                resp = conn.getresponse()
                body = resp.read().decode("utf-8", errors="replace")
                if resp.status != 200 or "photodedupe" not in body:
                    print(f"smoke-test failed: GET / returned {resp.status}", file=sys.stderr)
                    return 1

                conn.request("GET", "/api/state", headers={"X-Session-Token": handle.token})
                resp2 = conn.getresponse()
                payload = json.loads(resp2.read().decode("utf-8"))
                if resp2.status != 200 or "settings" not in payload:
                    print(
                        f"smoke-test failed: GET /api/state returned {resp2.status}",
                        file=sys.stderr,
                    )
                    return 1
            finally:
                conn.close()

    print("smoke-test OK: HEIC decode + localhost UI verified")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="photodedupe-app",
        description="Launch the local photodedupe web UI in your browser.",
    )
    parser.add_argument("--db", help="path to the SQLite database (default: per-user app data)")
    parser.add_argument("--port", type=int, default=0, help="localhost port (default: auto)")
    parser.add_argument(
        "--no-browser", action="store_true", help="start server without opening a browser tab"
    )
    parser.add_argument("--pick-folder", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--smoke-test", action="store_true", help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    guard_stdio()
    args = build_parser().parse_args(argv)

    if args.pick_folder:
        return ui_server.run_tk_folder_picker()
    if args.smoke_test:
        return run_smoke_test()

    db_path = Path(args.db) if args.db else default_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    setup_logging(db_path, verbose=False)

    handle = ui_server.create_server(db_path, port=args.port, open_browser=not args.no_browser)
    print(f"photodedupe local UI running at {handle.url}")
    try:
        handle.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        handle.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
