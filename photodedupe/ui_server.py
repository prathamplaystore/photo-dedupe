"""Localhost HTTP server and JSON/thumbnail API for ``photodedupe ui``.

Uses Python's stdlib ``ThreadingHTTPServer`` bound strictly to ``127.0.0.1``:
  * Validates ``Host`` header against ``127.0.0.1:<port>`` / ``localhost:<port>``
    on every request to block DNS-rebinding attacks.
  * Issues a per-server random session token set as an ``HttpOnly; SameSite=Strict``
    cookie on ``GET /?token=<token>``.
  * Enforces valid session cookie or ``X-Session-Token`` on all ``GET /api/*``
    requests, and strictly requires ``X-Session-Token`` on all ``POST /api/*``
    requests to block cross-site reads and CSRF writes.
  * Never accepts raw filesystem paths for reading thumbnails or opening folders;
    always looks up integer IDs in SQLite.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Self

from . import db, quarantine, reportphase, thumbs
from .constants import VIDEO_EXTENSIONS
from .runner import BusyError, ScanRunner

log = logging.getLogger("photodedupe.ui_server")

SESSION_COOKIE_NAME = "photodedupe_session"
VALID_DISTANCES = frozenset({4, 7, 10})
VALID_WORKERS = frozenset({4, 8, 16})

_THUMB_RE = re.compile(r"^/api/thumb/(\d+)$")
_GROUP_DECISION_RE = re.compile(r"^/api/groups/([0-9a-fA-F]+)/decision$")

_ASSET_CONTENT_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
}

_FALLBACK_INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Photo Dedupe</title>
</head>
<body>
  <h1>Photo Dedupe</h1>
  <p>Local API server is running.</p>
</body>
</html>
"""


def assets_dir() -> Path:
    """Resolve the UI static assets directory (source checkout or PyInstaller bundle)."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / "photodedupe" / "ui_assets"
    return Path(__file__).resolve().parent / "ui_assets"


def run_tk_folder_picker() -> int:
    """Internal helper invoked as a subprocess on Windows to run Tk on its main thread."""
    try:
        import tkinter
        from tkinter import filedialog
    except Exception:
        return 1

    try:
        root = tkinter.Tk()
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        chosen = filedialog.askdirectory(title="Choose a photo folder")
        root.destroy()
    except Exception:
        return 1

    if chosen:
        print(chosen)
    return 0


def pick_folder_native() -> dict:
    """Open a native OS folder picker in a short-lived subprocess.

    Returns ``{"path": str | None, "cancelled": bool, "unsupported": bool}``.
    Never runs Tk/Cocoa inside an HTTP worker thread.
    """
    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                [
                    "osascript",
                    "-e",
                    'POSIX path of (choose folder with prompt "Choose a photo folder")',
                ],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return {"path": None, "cancelled": False, "unsupported": True}

        if proc.returncode == 0:
            raw = proc.stdout.strip()
            if raw:
                cleaned = raw.rstrip("/") or "/"
                return {"path": cleaned, "cancelled": False, "unsupported": False}
            return {"path": None, "cancelled": True, "unsupported": False}
        err_text = (proc.stderr or "").lower()
        if "user canceled" in err_text or "-128" in err_text:
            return {"path": None, "cancelled": True, "unsupported": False}
        return {"path": None, "cancelled": False, "unsupported": True}

    if sys.platform == "win32":
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--pick-folder"]
        else:
            cmd = [sys.executable, "-m", "photodedupe", "ui", "--pick-folder"]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return {"path": None, "cancelled": False, "unsupported": True}

        if proc.returncode == 0:
            chosen = proc.stdout.strip()
            if chosen:
                return {"path": os.path.abspath(chosen), "cancelled": False, "unsupported": False}
            return {"path": None, "cancelled": True, "unsupported": False}
        return {"path": None, "cancelled": False, "unsupported": True}

    return {"path": None, "cancelled": False, "unsupported": True}


def _classify_phone_kind(name: str, instance_id: str = "") -> str:
    combined = f"{name} {instance_id}".lower()
    if any(k in combined for k in ("iphone", "ipad", "apple", "vid_05ac")):
        return "iphone"
    return "android"


def detect_connected_phones() -> list[dict[str, str]]:
    """Best-effort, fast detection of USB phones (MTP/PTP) without reading storage.

    Returns a list of ``{"name": str, "kind": "android" | "iphone"}``. Never
    raises or blocks scans; returns ``[]`` if unavailable or timed out.
    """
    phones: list[dict[str, str]] = []
    seen: set[str] = set()
    if sys.platform == "win32":
        ps_cmd = (
            "Get-PnpDevice -Class WPD -Status OK -ErrorAction SilentlyContinue "
            "| Where-Object { $_.InstanceId -like 'USB\\*' } "
            "| Select-Object FriendlyName, InstanceId | ConvertTo-Json -Compress"
        )
        kwargs: dict = {
            "capture_output": True,
            "text": True,
            "timeout": 4,
            "check": False,
        }
        create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if create_no_window:
            kwargs["creationflags"] = create_no_window
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                **kwargs,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        raw = (proc.stdout or "").strip()
        if proc.returncode != 0 or not raw:
            return []
        try:
            parsed = json.loads(raw)
        except ValueError:
            return []
        items = parsed if isinstance(parsed, list) else [parsed]
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("FriendlyName") or "").strip()
            inst = str(item.get("InstanceId") or "").strip()
            if not name or name.lower() in seen:
                continue
            seen.add(name.lower())
            phones.append({"name": name, "kind": _classify_phone_kind(name, inst)})
        return phones

    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["system_profiler", "SPUSBDataType", "-json"],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        raw = (proc.stdout or "").strip()
        if proc.returncode != 0 or not raw:
            return []
        try:
            data = json.loads(raw)
        except ValueError:
            return []

        def _walk_usb(node: object) -> None:
            if isinstance(node, list):
                for child in node:
                    _walk_usb(child)
            elif isinstance(node, dict):
                name = str(node.get("_name") or "").strip()
                vendor = str(node.get("manufacturer") or "").strip()
                low = f"{name} {vendor}".lower()
                if (
                    name
                    and name.lower() not in seen
                    and any(
                        k in low
                        for k in (
                            "iphone",
                            "ipad",
                            "android",
                            "galaxy",
                            "pixel",
                            "oneplus",
                            "xiaomi",
                        )
                    )
                ):
                    seen.add(name.lower())
                    phones.append({"name": name, "kind": _classify_phone_kind(name, vendor)})
                for child in node.values():
                    if isinstance(child, (list, dict)):
                        _walk_usb(child)

        _walk_usb(data)
        return phones

    return []


def _open_folder_in_os(folder_path: str) -> None:
    if sys.platform == "win32":
        os.startfile(folder_path)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", folder_path])
    else:
        subprocess.Popen(["xdg-open", folder_path])


def _parse_json_list(raw: str | None) -> list:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _format_member(
    m: dict,
    *,
    selected_keep: str,
    recommended_keep: str,
    will_move: bool = True,
    already_quarantined: bool = False,
) -> dict:
    path = m["path"]
    ext = (m.get("ext") or os.path.splitext(path)[1]).lower()
    file_id = m["id"]
    is_keep = path == selected_keep
    return {
        "file_id": file_id,
        "id": file_id,
        "path": path,
        "filename": os.path.basename(path),
        "parent_folder": os.path.basename(os.path.dirname(path)),
        "drive_label": m.get("drive_label") or "",
        "size_bytes": int(m.get("size_bytes") or 0),
        "mtime": m.get("mtime"),
        "ext": ext,
        "is_video": ext in VIDEO_EXTENSIONS,
        "exif_datetime": m.get("exif_datetime"),
        "exif_camera": m.get("exif_camera"),
        "media_duration": m.get("media_duration"),
        "cues": m.get("cues") or [],
        "is_exact_remove": bool(m.get("is_exact_remove", False)),
        "distance_to_keep": m.get("distance_to_keep"),
        "is_recommended_keep": path == recommended_keep,
        "is_selected_keep": is_keep,
        "will_move": (not is_keep) and bool(will_move) and (not already_quarantined),
        "already_quarantined": bool(already_quarantined),
        "thumb_url": f"/api/thumb/{file_id}",
    }


def _enrich_members_for_picker(members: list[dict]) -> list[dict]:
    enriched: list[dict] = []
    for m in members:
        if not isinstance(m, dict) or not m.get("path"):
            continue
        item = dict(m)
        item["size_bytes"] = int(item.get("size_bytes") or 0)
        item["mtime"] = float(item["mtime"]) if item.get("mtime") is not None else 0.0
        if "has_exif" not in item:
            item["has_exif"] = bool(
                item.get("exif_datetime") or item.get("exif_camera") or item.get("exif_gps")
            )
        enriched.append(item)
    return enriched


def _compute_similar_bulk(conn: sqlite3.Connection, strategy: str) -> tuple[dict, list[tuple]]:
    """Compute exact live preview & update tuples for bulk similar-group approval."""
    if strategy not in reportphase.VALID_STRATEGIES:
        raise ValueError(f"Unknown strategy: {strategy!r}")

    rows = conn.execute(
        "SELECT r.group_key, r.recommended_keep, r.members_json, "
        "       d.status AS decision_status, d.strategy AS decision_strategy, "
        "       d.keep_path AS decision_keep_path "
        "FROM report r "
        "LEFT JOIN group_decisions d ON d.group_key = r.group_key "
        "WHERE r.match_type = 'near' "
        "ORDER BY r.wasted_bytes DESC, r.group_id ASC"
    ).fetchall()

    group_count = 0
    kept_count = 0
    kept_bytes = 0
    quarantine_count = 0
    quarantine_bytes = 0
    skipped_groups = 0
    manual_preserved = 0
    manual_preserved_files = 0
    updates: list[tuple[str, str, str, str, float]] = []
    now = time.time()

    settings = db.get_settings(conn)
    max_distance = settings["similarity_distance"]

    for r in rows:
        if r["decision_status"] == "skipped":
            skipped_groups += 1
            continue
        members = _enrich_members_for_picker(_parse_json_list(r["members_json"]))
        if len(members) < 2:
            continue
        # Preserve groups where the user manually picked a keeper by hand.
        if r["decision_status"] == "approved" and r["decision_strategy"] == "manual":
            manual_preserved += 1
            keep_p = r["decision_keep_path"] or r["recommended_keep"]
            manual_others = reportphase.filter_removals_by_distance(members, keep_p, max_distance)
            manual_preserved_files += len(manual_others)
            continue
        keep = reportphase._pick_keep(members, strategy=strategy, match_type="near")
        others = reportphase.filter_removals_by_distance(members, keep["path"], max_distance)
        if not others:
            continue

        group_count += 1
        kept_count += 1
        kept_bytes += keep["size_bytes"]
        quarantine_count += len(others)
        quarantine_bytes += sum(o["size_bytes"] for o in others)
        updates.append((r["group_key"], "approved", keep["path"], strategy, now))

    summary = {
        "strategy": strategy,
        "group_count": group_count,
        "kept_count": kept_count,
        "kept_bytes": kept_bytes,
        "quarantine_count": quarantine_count,
        "quarantine_bytes": quarantine_bytes,
        "skipped_groups": skipped_groups,
        "manual_preserved": manual_preserved,
        "manual_preserved_files": manual_preserved_files,
    }
    return summary, updates


def _active_similar_strategy(conn: sqlite3.Connection) -> str | None:
    rows = conn.execute(
        "SELECT DISTINCT d.strategy "
        "FROM report r "
        "INNER JOIN group_decisions d ON d.group_key = r.group_key "
        "WHERE r.match_type = 'near' AND d.status = 'approved'"
    ).fetchall()
    strategies = {r["strategy"] for r in rows if r["strategy"]}
    if not strategies:
        return None
    if strategies == {"keep_original"}:
        return "keep_original"
    if strategies == {"keep_smaller"}:
        return "keep_smaller"
    return "custom"


_TOKEN_QUERY_RE = re.compile(r"(token=)[^&\s\"']+", re.IGNORECASE)


class _DedupeHTTPServer(ThreadingHTTPServer):
    # On Windows, SO_REUSEADDR lets two processes bind the same port simultaneously.
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        *,
        db_path: Path,
        runner: ScanRunner,
        token: str,
        cache_dir: Path,
    ) -> None:
        self.db_path = db_path
        self.runner = runner
        self.token = token
        # Separate read-only cookie secret so cross-port cookies on 127.0.0.1
        # cannot be replayed as X-Session-Token on write endpoints.
        self.cookie_token = secrets.token_urlsafe(32)
        self.cache_dir = cache_dir
        super().__init__(server_address, handler_cls)
        self.cookie_name = f"{SESSION_COOKIE_NAME}_{self.server_port}"


class _UIRequestHandler(BaseHTTPRequestHandler):
    server: _DedupeHTTPServer  # type: ignore[assignment]
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:
        try:
            rendered = format % args
        except Exception:
            rendered = f"{format} {args!r}"
        sanitized = _TOKEN_QUERY_RE.sub(r"\1<redacted>", rendered)
        log.debug("%s - %s", self.address_string(), sanitized)

    # --- security helpers ------------------------------------------------------

    def _check_host(self) -> bool:
        port = self.server.server_port
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        host_hdr = (self.headers.get("Host") or "").strip().lower()
        return host_hdr in allowed

    def _token_matches(self, candidate: str | None) -> bool:
        if not candidate:
            return False
        try:
            return hmac.compare_digest(candidate, self.server.token)
        except TypeError:
            return False

    def _cookie_matches(self, candidate: str | None) -> bool:
        if not candidate:
            return False
        try:
            return hmac.compare_digest(candidate, self.server.cookie_token)
        except TypeError:
            return False

    def _cookie_token(self) -> str | None:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        cookie: SimpleCookie = SimpleCookie()
        try:
            cookie.load(raw)
        except Exception:
            return None
        morsel = cookie.get(self.server.cookie_name)
        return morsel.value if morsel is not None else None

    def _header_token(self) -> str | None:
        val = (self.headers.get("X-Session-Token") or "").strip()
        return val or None

    def _require_get_auth(self) -> bool:
        return self._cookie_matches(self._cookie_token()) or self._token_matches(
            self._header_token()
        )

    def _require_post_auth(self) -> bool:
        return self._token_matches(self._header_token())

    # --- response helpers ------------------------------------------------------

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(
        self,
        status: int,
        payload: dict,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        headers = {"Cache-Control": "no-store"}
        if extra_headers:
            headers.update(extra_headers)
        body = json.dumps(payload).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8", extra_headers=headers)

    def _read_json_body(self) -> dict | None:
        length_raw = self.headers.get("Content-Length")
        if not length_raw:
            return {}
        try:
            length = int(length_raw)
        except ValueError:
            return None
        if length < 0 or length > 2 * 1024 * 1024:
            return None
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        return parsed if isinstance(parsed, dict) else None

    # --- GET dispatch ----------------------------------------------------------

    def do_GET(self) -> None:
        if not self._check_host():
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden host."})
            return

        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            self._handle_index(query)
            return

        if path.startswith("/assets/"):
            self._handle_asset(path[len("/assets/") :])
            return

        if path.startswith("/api/"):
            if not self._require_get_auth():
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Unauthorized."})
                return
            self._dispatch_api_get(path, query)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found."})

    def _handle_index(self, query: dict[str, list[str]]) -> None:
        q_tokens = query.get("token")
        extra_headers: dict[str, str] = {
            "Cache-Control": "no-store",
            "Content-Security-Policy": (
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self'; object-src 'none'; base-uri 'none'; "
                "form-action 'none'; frame-ancestors 'none'"
            ),
        }
        authenticated = False

        if q_tokens is not None:
            candidate = q_tokens[0] if q_tokens else ""
            if not self._token_matches(candidate):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Invalid session token."})
                return
            authenticated = True
            extra_headers["Set-Cookie"] = (
                f"{self.server.cookie_name}={self.server.cookie_token}; "
                "HttpOnly; SameSite=Strict; Path=/"
            )
        elif self._require_get_auth():
            authenticated = True

        index_path = assets_dir() / "index.html"
        if index_path.is_file():
            html = index_path.read_text(encoding="utf-8")
        else:
            html = _FALLBACK_INDEX_HTML

        if authenticated and "</head>" in html:
            meta_tag = f'  <meta name="photodedupe-token" content="{self.server.token}">\n</head>'
            html = html.replace("</head>", meta_tag, 1)

        self._send_bytes(
            HTTPStatus.OK,
            html.encode("utf-8"),
            "text/html; charset=utf-8",
            extra_headers=extra_headers,
        )

    def _handle_asset(self, rel_name: str) -> None:
        if (
            not rel_name
            or "/" in rel_name
            or "\\" in rel_name
            or ".." in rel_name
            or "\0" in rel_name
        ):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Asset not found."})
            return

        base = assets_dir().resolve()
        target = (base / rel_name).resolve()
        try:
            if os.path.commonpath([str(base), str(target)]) != str(base):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden asset path."})
                return
        except ValueError:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden asset path."})
            return

        if not target.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Asset not found."})
            return

        ctype = _ASSET_CONTENT_TYPES.get(target.suffix.lower(), "application/octet-stream")
        self._send_bytes(
            HTTPStatus.OK,
            target.read_bytes(),
            ctype,
            extra_headers={"Cache-Control": "no-cache"},
        )

    def _dispatch_api_get(self, path: str, query: dict[str, list[str]]) -> None:
        if path == "/api/state":
            self._api_get_state()
            return
        if path == "/api/phones":
            self._send_json(HTTPStatus.OK, {"phones": detect_connected_phones()})
            return
        if path == "/api/settings":
            self._api_get_settings()
            return
        if path == "/api/scan/status":
            self._send_json(HTTPStatus.OK, self.server.runner.status())
            return
        if path == "/api/groups":
            self._api_get_groups(query)
            return
        if path == "/api/groups/bulk-preview":
            self._api_get_bulk_preview(query)
            return
        if path == "/api/quarantine/plan":
            self._api_get_quarantine_plan()
            return

        thumb_match = _THUMB_RE.match(path)
        if thumb_match:
            self._api_get_thumb(int(thumb_match.group(1)))
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Endpoint not found."})

    def _api_get_state(self) -> None:
        conn = db.connect(self.server.db_path)
        try:
            roots_rows = conn.execute(
                "SELECT drive_label, root_path, updated_at FROM scan_roots ORDER BY drive_label"
            ).fetchall()
            scan_roots = [
                {
                    "label": r["drive_label"],
                    "path": r["root_path"],
                    "updated_at": r["updated_at"],
                }
                for r in roots_rows
            ]
            settings = db.get_settings(conn)
            file_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            group_row = conn.execute(
                "SELECT "
                "  COUNT(*) AS total_groups, "
                "  SUM(CASE WHEN r.match_type = 'exact' THEN 1 ELSE 0 END) AS exact_groups, "
                "  SUM(CASE WHEN r.match_type = 'near' THEN 1 ELSE 0 END) AS similar_groups, "
                "  SUM(CASE WHEN d.status = 'approved' THEN 1 ELSE 0 END) AS approved_groups, "
                "  SUM(CASE WHEN d.status = 'skipped' THEN 1 ELSE 0 END) AS skipped_groups, "
                "  COALESCE(SUM(r.wasted_bytes), 0) AS total_wasted_bytes "
                "FROM report r "
                "LEFT JOIN group_decisions d ON d.group_key = r.group_key"
            ).fetchone()
            total_groups = int(group_row["total_groups"] or 0)
            exact_groups = int(group_row["exact_groups"] or 0)
            similar_groups = int(group_row["similar_groups"] or 0)
            approved_groups = int(group_row["approved_groups"] or 0)
            skipped_groups = int(group_row["skipped_groups"] or 0)
            pending_groups = max(0, total_groups - approved_groups - skipped_groups)
            total_wasted_bytes = int(group_row["total_wasted_bytes"] or 0)

            # Surface the latest un-undone batch that still has restorable moves
            # (including interrupted 'moving' rows from a crash on file #1).
            batch_row = conn.execute(
                "SELECT b.batch_id, b.created_at, b.quarantine_root, b.file_count, "
                "       b.total_bytes, b.undone_at, "
                "       COUNT(m.id) AS active_moves, "
                "       COALESCE(SUM(m.size_bytes), 0) AS active_bytes "
                "FROM quarantine_batches b "
                "INNER JOIN quarantine_moves m "
                "  ON m.batch_id = b.batch_id "
                " AND m.status IN ('moved', 'moving', 'undo_conflict', 'undo_missing') "
                "WHERE b.undone_at IS NULL "
                "GROUP BY b.batch_id "
                "ORDER BY b.batch_id DESC LIMIT 1"
            ).fetchone()
            if batch_row is not None:
                last_batch = {
                    "batch_id": batch_row["batch_id"],
                    "created_at": batch_row["created_at"],
                    "quarantine_root": batch_row["quarantine_root"],
                    "file_count": max(
                        int(batch_row["file_count"] or 0), int(batch_row["active_moves"] or 0)
                    ),
                    "total_bytes": max(
                        int(batch_row["total_bytes"] or 0), int(batch_row["active_bytes"] or 0)
                    ),
                    "undone_at": batch_row["undone_at"],
                }
            else:
                last_batch = None
        finally:
            conn.close()

        self._send_json(
            HTTPStatus.OK,
            {
                "db_path": str(self.server.db_path),
                "scan_roots": scan_roots,
                "settings": settings,
                "scan_status": self.server.runner.status(),
                "counts": {
                    "files": int(file_count),
                    "groups": total_groups,
                    "exact_groups": exact_groups,
                    "similar_groups": similar_groups,
                    "approved_groups": approved_groups,
                    "skipped_groups": skipped_groups,
                    "pending_groups": pending_groups,
                    "total_wasted_bytes": total_wasted_bytes,
                },
                "last_batch": last_batch,
            },
        )

    def _api_get_settings(self) -> None:
        conn = db.connect(self.server.db_path)
        try:
            settings = db.get_settings(conn)
        finally:
            conn.close()
        self._send_json(HTTPStatus.OK, settings)

    def _api_get_groups(self, query: dict[str, list[str]]) -> None:
        flt = (query.get("filter", ["all"])[0] or "all").strip().lower()
        if flt == "near":
            flt = "similar"
        if flt not in ("all", "exact", "similar"):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid filter: {flt!r}"})
            return

        try:
            offset = max(0, int(query.get("offset", ["0"])[0]))
            limit = min(200, max(1, int(query.get("limit", ["50"])[0])))
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid offset or limit."})
            return

        where_sql = ""
        if flt == "exact":
            where_sql = "WHERE r.match_type = 'exact'"
        elif flt == "similar":
            where_sql = "WHERE r.match_type = 'near'"

        conn = db.connect(self.server.db_path)
        try:
            settings = db.get_settings(conn)
            max_distance = settings["similarity_distance"]
            active_moved = quarantine._active_quarantined_sources(conn)
            total = conn.execute(f"SELECT COUNT(*) FROM report r {where_sql}").fetchone()[0]
            rows = conn.execute(
                "SELECT r.*, d.status AS decision_status, d.keep_path AS decision_keep_path, "
                "       d.strategy AS decision_strategy "
                "FROM report r "
                "LEFT JOIN group_decisions d ON d.group_key = r.group_key "
                f"{where_sql} "
                "ORDER BY r.wasted_bytes DESC, r.group_id ASC "
                "LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        finally:
            conn.close()

        groups_out: list[dict] = []
        for r in rows:
            raw_members = _parse_json_list(r["members_json"])
            member_paths = [m["path"] for m in raw_members if isinstance(m, dict) and m.get("path")]
            rec_keep = r["recommended_keep"] or ""
            dec_keep = r["decision_keep_path"]
            selected_keep = dec_keep if (dec_keep and dec_keep in member_paths) else rec_keep

            raw_status = r["decision_status"]
            decision_status = raw_status if raw_status in ("approved", "skipped") else "pending"
            strategy = r["decision_strategy"]
            match_type = r["match_type"] or "exact"

            enriched_members = _enrich_members_for_picker(raw_members)
            if match_type == "near":
                removable_paths = {
                    m["path"]
                    for m in reportphase.filter_removals_by_distance(
                        enriched_members, selected_keep, max_distance
                    )
                }
            else:
                removable_paths = {p for p in member_paths if p != selected_keep}

            formatted_members = [
                _format_member(
                    m,
                    selected_keep=selected_keep,
                    recommended_keep=rec_keep,
                    will_move=(m["path"] in removable_paths),
                    already_quarantined=(
                        os.path.normcase(os.path.abspath(m["path"])) in active_moved
                        and not os.path.exists(m["path"])
                    ),
                )
                for m in raw_members
                if isinstance(m, dict) and m.get("path")
            ]

            if formatted_members:
                wasted = sum(m["size_bytes"] for m in formatted_members if m["will_move"])
            else:
                wasted = int(r["wasted_bytes"] or 0)

            has_exact_subcopies = match_type == "near" and any(
                m["is_exact_remove"] for m in formatted_members
            )

            # Keep keeper_reasons accurate after manual keeper swaps or keep_smaller choices.
            keep_obj = next((m for m in enriched_members if m["path"] == selected_keep), None)
            others_objs = [m for m in enriched_members if m["path"] != selected_keep]
            if strategy == "manual" and selected_keep != rec_keep:
                keeper_reasons = ["Hand-picked by you to keep"]
            elif strategy == "keep_smaller" and match_type == "near" and keep_obj is not None:
                keeper_reasons = reportphase._keeper_reasons(
                    keep_obj, others_objs, strategy="keep_smaller", match_type="near"
                )
            elif selected_keep != rec_keep and keep_obj is not None:
                keeper_reasons = ["Hand-picked by you to keep"]
            else:
                keeper_reasons = _parse_json_list(r["keeper_reasons_json"])

            groups_out.append(
                {
                    "group_id": r["group_id"],
                    "group_key": r["group_key"],
                    "match_type": match_type,
                    "file_count": r["file_count"],
                    "size_bytes": int(r["size_bytes"] or 0),
                    "wasted_bytes": wasted,
                    "cross_drive": bool(r["cross_drive"]),
                    "recommended_keep": rec_keep,
                    "selected_keep": selected_keep,
                    "decision_status": decision_status,
                    "strategy": strategy,
                    "keeper_reasons": keeper_reasons,
                    "has_exact_subcopies": has_exact_subcopies,
                    "members": formatted_members,
                }
            )

        self._send_json(
            HTTPStatus.OK,
            {
                "filter": flt,
                "offset": offset,
                "limit": limit,
                "total": int(total),
                "groups": groups_out,
            },
        )

    def _api_get_bulk_preview(self, query: dict[str, list[str]]) -> None:
        strategy = (query.get("strategy", ["keep_original"])[0] or "keep_original").strip()
        if strategy not in reportphase.VALID_STRATEGIES:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid strategy: {strategy!r}"})
            return

        conn = db.connect(self.server.db_path)
        try:
            summary, _ = _compute_similar_bulk(conn, strategy)
        finally:
            conn.close()
        self._send_json(HTTPStatus.OK, summary)

    def _api_get_quarantine_plan(self) -> None:
        conn = db.connect(self.server.db_path)
        try:
            plan = quarantine.plan_quarantine(conn, mode="approved")
            similar_strategy = _active_similar_strategy(conn)
        finally:
            conn.close()

        self._send_json(
            HTTPStatus.OK,
            {
                **plan,
                "similar_strategy": similar_strategy,
            },
        )

    def _api_get_thumb(self, file_id: int) -> None:
        conn = db.connect(self.server.db_path)
        try:
            row = conn.execute(
                "SELECT id, path, size_bytes, mtime FROM files WHERE id = ?", (file_id,)
            ).fetchone()
        finally:
            conn.close()

        if row is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "File not found."})
            return

        data, content_type = thumbs.get_thumbnail(
            row["path"],
            int(row["id"]),
            int(row["size_bytes"] or 0),
            float(row["mtime"] or 0.0),
            self.server.cache_dir,
        )
        self._send_bytes(
            HTTPStatus.OK,
            data,
            content_type,
            extra_headers={"Cache-Control": "private, max-age=3600"},
        )

    # --- POST dispatch ---------------------------------------------------------

    def do_POST(self) -> None:
        if not self._check_host():
            self.close_connection = True
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden host."})
            return

        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        if not path.startswith("/api/"):
            self.close_connection = True
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found."})
            return

        if not self._require_post_auth():
            self.close_connection = True
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Missing or invalid session token."})
            return

        body = self._read_json_body()
        if body is None:
            self.close_connection = True
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON request body."})
            return

        if path == "/api/settings":
            self._api_post_settings(body)
            return
        if path == "/api/pick-folder":
            self._send_json(HTTPStatus.OK, pick_folder_native())
            return
        if path == "/api/scan/start":
            self._api_post_scan_start(body)
            return
        if path == "/api/scan/pause":
            self._send_json(HTTPStatus.OK, self.server.runner.pause())
            return
        if path == "/api/scan/resume":
            self._send_json(HTTPStatus.OK, self.server.runner.resume())
            return
        if path == "/api/scan/cancel":
            self._send_json(HTTPStatus.OK, self.server.runner.cancel())
            return
        if path == "/api/groups/bulk":
            self._api_post_groups_bulk(body)
            return
        if path == "/api/quarantine/apply":
            self._api_post_quarantine_apply()
            return
        if path == "/api/quarantine/undo":
            self._api_post_quarantine_undo(body)
            return
        if path == "/api/open-folder":
            self._api_post_open_folder(body)
            return
        if path == "/api/shutdown":
            self._api_post_shutdown()
            return

        decision_match = _GROUP_DECISION_RE.match(path)
        if decision_match:
            self._api_post_group_decision(decision_match.group(1), body)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Endpoint not found."})

    def _api_post_settings(self, body: dict) -> None:
        updates: dict = {}
        if "similarity_distance" in body:
            val = body["similarity_distance"]
            if isinstance(val, bool) or not isinstance(val, int) or val not in VALID_DISTANCES:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "similarity_distance must be 4, 7, or 10."},
                )
                return
            updates["similarity_distance"] = val

        if "workers" in body:
            val = body["workers"]
            if isinstance(val, bool) or not isinstance(val, int) or val not in VALID_WORKERS:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "workers must be 4, 8, or 16."},
                )
                return
            updates["workers"] = val

        if "near_matching_enabled" in body:
            val = body["near_matching_enabled"]
            if not isinstance(val, bool):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "near_matching_enabled must be true or false."},
                )
                return
            updates["near_matching_enabled"] = val

        runner = self.server.runner
        with runner.write_lock:
            if runner.is_running():
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {"error": "Pause the scan before changing Settings."},
                )
                return

            conn = db.connect(self.server.db_path)
            try:
                old_settings = db.get_settings(conn)
                new_settings = db.set_settings(conn, updates)
                regroup_needed = (
                    new_settings["similarity_distance"] != old_settings["similarity_distance"]
                    or new_settings["near_matching_enabled"]
                    != old_settings["near_matching_enabled"]
                )
                file_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
                regrouped = False
                if regroup_needed and file_count > 0:
                    runner._regroup_unlocked(conn=conn)
                    regrouped = True
            finally:
                conn.close()

        self._send_json(
            HTTPStatus.OK,
            {"settings": new_settings, "regrouped": regrouped},
        )

    def _api_post_scan_start(self, body: dict) -> None:
        drives = body.get("drives")
        if not isinstance(drives, list) or not drives:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "Provide at least one folder to scan."},
            )
            return

        try:
            snap = self.server.runner.start(drives)
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        except BusyError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
            return

        self._send_json(HTTPStatus.OK, snap)

    def _api_post_group_decision(self, group_key: str, body: dict) -> None:
        status = body.get("status")
        if status not in ("approved", "skipped", "pending"):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "status must be 'approved', 'skipped', or 'pending'."},
            )
            return

        keep_path = body.get("keep_path")
        if keep_path is not None and not isinstance(keep_path, str):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "keep_path must be a string."})
            return

        runner = self.server.runner
        with runner.write_lock:
            conn = db.connect(self.server.db_path)
            try:
                row = conn.execute(
                    "SELECT recommended_keep, members_json, all_paths FROM report "
                    "WHERE group_key = ?",
                    (group_key,),
                ).fetchone()
                if row is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Group not found."})
                    return

                members = _parse_json_list(row["members_json"])
                member_paths = {m["path"] for m in members if isinstance(m, dict) and m.get("path")}
                if not member_paths and row["all_paths"]:
                    member_paths = {p.strip() for p in row["all_paths"].split(" | ") if p.strip()}

                if keep_path is not None and keep_path not in member_paths:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "keep_path is not a member of this group."},
                    )
                    return

                chosen_keep = keep_path or row["recommended_keep"]
                if status == "pending" and keep_path is None:
                    with conn:
                        conn.execute(
                            "DELETE FROM group_decisions WHERE group_key = ?", (group_key,)
                        )
                else:
                    with conn:
                        conn.execute(
                            "INSERT INTO group_decisions "
                            "(group_key, status, keep_path, strategy, updated_at) "
                            "VALUES (?, ?, ?, 'manual', ?) "
                            "ON CONFLICT(group_key) DO UPDATE SET "
                            "  status = excluded.status, "
                            "  keep_path = excluded.keep_path, "
                            "  strategy = excluded.strategy, "
                            "  updated_at = excluded.updated_at",
                            (group_key, status, chosen_keep, time.time()),
                        )
            finally:
                conn.close()

        self._send_json(
            HTTPStatus.OK,
            {
                "group_key": group_key,
                "status": status,
                "keep_path": chosen_keep,
            },
        )

    def _api_post_groups_bulk(self, body: dict) -> None:
        match_type = body.get("match_type")
        if match_type not in ("exact", "similar"):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "match_type must be 'exact' or 'similar'."},
            )
            return

        runner = self.server.runner

        if match_type == "exact":
            action = body.get("action")
            if action not in ("approve", "clear"):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "action must be 'approve' or 'clear' for exact copies."},
                )
                return

            with runner.write_lock:
                conn = db.connect(self.server.db_path)
                try:
                    exact_rows = conn.execute(
                        "SELECT r.group_key, r.recommended_keep, r.wasted_bytes, r.file_count, "
                        "       d.status AS existing_status, d.keep_path AS existing_keep "
                        "FROM report r "
                        "LEFT JOIN group_decisions d ON d.group_key = r.group_key "
                        "WHERE r.match_type = 'exact'"
                    ).fetchall()
                    near_rows = conn.execute(
                        "SELECT members_json FROM report WHERE match_type = 'near'"
                    ).fetchall()
                    exact_subcopies = sum(
                        sum(
                            1
                            for m in _parse_json_list(nr["members_json"])
                            if isinstance(m, dict) and m.get("is_exact_remove")
                        )
                        for nr in near_rows
                    )

                    if action == "approve":
                        now = time.time()
                        # Never overwrite groups the user explicitly skipped.
                        eligible_rows = [r for r in exact_rows if r["existing_status"] != "skipped"]
                        updates = [
                            (
                                r["group_key"],
                                "approved",
                                r["existing_keep"] or r["recommended_keep"],
                                "exact_bulk",
                                now,
                            )
                            for r in eligible_rows
                        ]
                        with conn:
                            conn.executemany(
                                "INSERT INTO group_decisions "
                                "(group_key, status, keep_path, strategy, updated_at) "
                                "VALUES (?, ?, ?, ?, ?) "
                                "ON CONFLICT(group_key) DO UPDATE SET "
                                "  status = excluded.status, "
                                "  keep_path = excluded.keep_path, "
                                "  strategy = excluded.strategy, "
                                "  updated_at = excluded.updated_at",
                                updates,
                            )
                        approved_count = len(eligible_rows)
                        quarantine_count = sum(max(0, r["file_count"] - 1) for r in eligible_rows)
                        quarantine_bytes = sum(int(r["wasted_bytes"] or 0) for r in eligible_rows)
                    else:
                        # Only clear approved exact groups; preserve user-skipped groups.
                        keys = [
                            (r["group_key"],)
                            for r in exact_rows
                            if r["existing_status"] == "approved"
                        ]
                        with conn:
                            conn.executemany(
                                "DELETE FROM group_decisions WHERE group_key = ?", keys
                            )
                        approved_count = 0
                        quarantine_count = 0
                        quarantine_bytes = 0
                finally:
                    conn.close()

            self._send_json(
                HTTPStatus.OK,
                {
                    "match_type": "exact",
                    "action": action,
                    "approved_groups": approved_count,
                    "total_groups": len(exact_rows),
                    "quarantine_count": quarantine_count,
                    "quarantine_bytes": quarantine_bytes,
                    "exact_subcopies_in_similar": exact_subcopies,
                },
            )
            return

        # match_type == "similar"
        action = body.get("action")
        if action == "clear":
            with runner.write_lock:
                conn = db.connect(self.server.db_path)
                try:
                    near_keys = [
                        (r["group_key"],)
                        for r in conn.execute(
                            "SELECT group_key FROM report WHERE match_type = 'near'"
                        ).fetchall()
                    ]
                    with conn:
                        conn.executemany(
                            "DELETE FROM group_decisions WHERE group_key = ?", near_keys
                        )
                finally:
                    conn.close()
            self._send_json(
                HTTPStatus.OK,
                {"match_type": "similar", "action": "clear", "cleared_groups": len(near_keys)},
            )
            return

        strategy = body.get("strategy")
        if strategy not in reportphase.VALID_STRATEGIES:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "strategy must be 'keep_original' or 'keep_smaller'."},
            )
            return

        if action == "preview":
            conn = db.connect(self.server.db_path)
            try:
                summary, _ = _compute_similar_bulk(conn, strategy)
            finally:
                conn.close()
            self._send_json(HTTPStatus.OK, summary)
            return

        if body.get("confirmed") is not True:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {
                    "error": (
                        "Confirmation is required before bulk-approving smaller & similar groups."
                    )
                },
            )
            return

        with runner.write_lock:
            conn = db.connect(self.server.db_path)
            try:
                summary, updates = _compute_similar_bulk(conn, strategy)
                with conn:
                    conn.executemany(
                        "INSERT INTO group_decisions "
                        "(group_key, status, keep_path, strategy, updated_at) "
                        "VALUES (?, ?, ?, ?, ?) "
                        "ON CONFLICT(group_key) DO UPDATE SET "
                        "  status = excluded.status, "
                        "  keep_path = excluded.keep_path, "
                        "  strategy = excluded.strategy, "
                        "  updated_at = excluded.updated_at",
                        updates,
                    )
            finally:
                conn.close()

        self._send_json(HTTPStatus.OK, summary)

    def _api_post_quarantine_apply(self) -> None:
        runner = self.server.runner
        with runner.write_lock:
            if runner.is_busy():
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {"error": "Finish or cancel the active scan before moving files."},
                )
                return

            conn = db.connect(self.server.db_path)
            try:
                result = quarantine.apply_quarantine(conn, mode="approved")
            finally:
                conn.close()

        self._send_json(HTTPStatus.OK, result)

    def _api_post_quarantine_undo(self, body: dict) -> None:
        batch_id = body.get("batch_id")
        if batch_id is not None and (isinstance(batch_id, bool) or not isinstance(batch_id, int)):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "batch_id must be an integer."})
            return

        runner = self.server.runner
        with runner.write_lock:
            if runner.is_busy():
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {"error": "Finish or cancel the active scan before undoing quarantine."},
                )
                return

            conn = db.connect(self.server.db_path)
            try:
                try:
                    result = quarantine.undo_batch(conn, batch_id=batch_id)
                except ValueError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
            finally:
                conn.close()

        if result.get("drive_disconnected"):
            self._send_json(HTTPStatus.CONFLICT, result)
            return

        self._send_json(HTTPStatus.OK, result)

    def _api_post_open_folder(self, body: dict) -> None:
        batch_id = body.get("batch_id")
        if isinstance(batch_id, bool) or not isinstance(batch_id, int):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "batch_id must be an integer."})
            return

        conn = db.connect(self.server.db_path)
        try:
            row = conn.execute(
                "SELECT quarantine_root FROM quarantine_batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
        finally:
            conn.close()

        if row is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Quarantine batch not found."})
            return

        raw_root = str(row["quarantine_root"] or "")
        target_dir: str | None = None
        if raw_root and os.path.isdir(raw_root):
            target_dir = raw_root
        else:
            for candidate in raw_root.split("; "):
                if candidate and os.path.isdir(candidate):
                    target_dir = candidate
                    break

        if target_dir is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Quarantine folder not found on disk."})
            return

        try:
            _open_folder_in_os(target_dir)
        except OSError as exc:
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": f"Could not open folder: {exc}"},
            )
            return

        self._send_json(HTTPStatus.OK, {"ok": True, "opened": target_dir})

    def _api_post_shutdown(self) -> None:
        self._send_json(HTTPStatus.OK, {"ok": True})
        threading.Thread(target=self.server.shutdown, daemon=True).start()


class UIServerHandle:
    """Lifecycle wrapper returned by :func:`create_server`."""

    def __init__(
        self,
        server: _DedupeHTTPServer,
        runner: ScanRunner,
        token: str,
        *,
        open_browser: bool = False,
    ) -> None:
        self.server = server
        self.runner = runner
        self.token = token
        self.open_browser = open_browser
        self._thread: threading.Thread | None = None
        self._closed = False

    @property
    def host(self) -> str:
        return str(self.server.server_address[0])

    @property
    def port(self) -> int:
        return int(self.server.server_port)

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def url(self) -> str:
        return f"{self.base_url}/?token={self.token}"

    def start_in_thread(self) -> UIServerHandle:
        if self._thread is not None and self._thread.is_alive():
            return self
        self._thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="photodedupe-http",
            daemon=True,
        )
        self._thread.start()
        if self.open_browser:
            webbrowser.open(self.url)
        return self

    def serve_forever(self) -> None:
        if self.open_browser:
            webbrowser.open(self.url)
        try:
            self.server.serve_forever(poll_interval=0.1)
        finally:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.runner.cancel(wait=True, timeout=5.0)
        if self._thread is not None and self._thread.is_alive():
            self.server.shutdown()
            self._thread.join(timeout=5.0)
        self.server.server_close()

    def __enter__(self) -> Self:
        return self.start_in_thread()

    def __exit__(self, *_exc) -> None:
        self.close()


def create_server(
    db_path: str | Path,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    open_browser: bool = False,
) -> UIServerHandle:
    """Initialize schema v2 and construct a secured localhost UI server."""
    if host != "127.0.0.1":
        raise ValueError("UI server must bind strictly to 127.0.0.1")

    db_file = Path(db_path)
    conn = db.open_db(db_file)
    conn.close()

    runner = ScanRunner(db_file)
    token = secrets.token_urlsafe(32)
    cache_dir = thumbs.default_cache_dir(db_file)
    httpd = _DedupeHTTPServer(
        ("127.0.0.1", port),
        _UIRequestHandler,
        db_path=db_file,
        runner=runner,
        token=token,
        cache_dir=cache_dir,
    )
    return UIServerHandle(httpd, runner, token, open_browser=open_browser)
