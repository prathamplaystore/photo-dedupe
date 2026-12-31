"""Reversible same-drive quarantine engine and undo support.

Moves explicitly approved duplicate files into
``<source_root>/_duplicates_review/<relative_path>`` on the same drive they
came from, with pre-move safety checks (keeper survival, ``samefile`` alias
blocking, and post-scan size/mtime verification), zero-overwrite file moves,
immediate SQLite + CSV manifest logging, and conflict-safe undo.
"""

from __future__ import annotations

import csv
import errno
import json
import logging
import os
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from . import db, reportphase

log = logging.getLogger("photodedupe.quarantine")

QUARANTINE_DIR_NAME = "_duplicates_review"
MANIFEST_FILENAME = "applied_log.csv"
MTIME_TOLERANCE_SECONDS = 2.0

MANIFEST_HEADER = [
    "timestamp",
    "batch_id",
    "group_key",
    "source_path",
    "dest_path",
    "size_bytes",
    "status",
]

VALID_MODES = frozenset({"approved", "exact_only", "csv"})

# Errnos / WinErrors indicating os.link() cannot be used (cross-device or
# filesystem without hard-link support such as FAT32/exFAT/network shares).
_LINK_FALLBACK_ERRNOS: frozenset[int] = frozenset(
    e
    for e in (
        getattr(errno, "EXDEV", None),
        getattr(errno, "EPERM", None),
        getattr(errno, "EACCES", None),
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "EMLINK", None),
        getattr(errno, "EINVAL", None),
        getattr(errno, "ENOSYS", None),
    )
    if e is not None
)
_LINK_FALLBACK_WINERRORS: frozenset[int] = frozenset({1, 5, 17, 50, 1142})


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _is_link_fallback_error(exc: OSError) -> bool:
    if exc.errno in _LINK_FALLBACK_ERRNOS:
        return True
    winerr = getattr(exc, "winerror", None)
    return winerr in _LINK_FALLBACK_WINERRORS


def _is_strictly_under(path: str, root: str) -> bool:
    """Return True if *path* is strictly inside directory *root*."""
    abs_path = os.path.normcase(os.path.abspath(path))
    abs_root = os.path.normcase(os.path.abspath(root))
    if abs_path == abs_root:
        return False
    try:
        return os.path.commonpath([abs_path, abs_root]) == abs_root
    except ValueError:
        return False


def resolve_source_root(conn: sqlite3.Connection, drive_label: str, path: str) -> str:
    """Resolve the source root directory for *path* under *drive_label*.

    Prefers the recorded ``scan_roots`` entry for ``drive_label``. For legacy
    v1 databases with no ``scan_roots`` row, computes ``os.path.commonpath`` of
    all ``files.path`` rows under that ``drive_label`` (using the file's parent
    directory if only a single file exists, or falling back to same-drive
    commonpath / parent directory / drive anchor on cross-drive ``ValueError``).
    """
    abs_src = os.path.abspath(path)
    label = drive_label

    if not label:
        row = conn.execute("SELECT drive_label FROM files WHERE path = ?", (path,)).fetchone()
        if row is not None and row["drive_label"]:
            label = row["drive_label"]

    if label:
        row = conn.execute(
            "SELECT root_path FROM scan_roots WHERE drive_label = ?", (label,)
        ).fetchone()
        if row is not None and row["root_path"]:
            return os.path.abspath(row["root_path"])

        file_rows = conn.execute(
            "SELECT path FROM files WHERE drive_label = ?", (label,)
        ).fetchall()
        abs_paths = sorted({os.path.abspath(r["path"]) for r in file_rows if r["path"]})
    else:
        abs_paths = []

    if not abs_paths:
        return os.path.dirname(abs_src) or Path(abs_src).anchor or abs_src

    if len(abs_paths) == 1:
        only = abs_paths[0]
        return os.path.dirname(only) or Path(only).anchor or only

    try:
        common = os.path.commonpath(abs_paths)
    except ValueError:
        # Windows cross-drive paths under the same label: try same-drive subset,
        # otherwise fall back to parent dir or drive anchor.
        src_drive = os.path.splitdrive(abs_src)[0].lower()
        same_drive = [p for p in abs_paths if os.path.splitdrive(p)[0].lower() == src_drive]
        if len(same_drive) >= 2:
            try:
                common = os.path.commonpath(same_drive)
            except ValueError:
                common = os.path.dirname(abs_src) or Path(abs_src).anchor or abs_src
        else:
            common = os.path.dirname(abs_src) or Path(abs_src).anchor or abs_src

    if os.path.normcase(common) == os.path.normcase(abs_src) or os.path.isfile(common):
        common = os.path.dirname(common) or Path(common).anchor or common
    return os.path.abspath(common)


def _quarantine_dest(src: str, root: str) -> tuple[str, str]:
    """Return ``(quarantine_root, dest_path)`` for moving *src* under *root*."""
    abs_src = os.path.abspath(src)
    abs_root = os.path.abspath(root)
    if _is_strictly_under(abs_src, abs_root):
        rel = os.path.relpath(abs_src, abs_root)
        if not rel.startswith("..") and not os.path.isabs(rel):
            q_root = os.path.join(abs_root, QUARANTINE_DIR_NAME)
            return q_root, os.path.join(q_root, rel)

    parent = os.path.dirname(abs_src)
    q_root = os.path.join(parent, QUARANTINE_DIR_NAME)
    return q_root, os.path.join(q_root, os.path.basename(abs_src))


def _copy_verify_unlink(
    src: str,
    dest: str,
    *,
    start_attempt: int = 0,
    allow_rename: bool = True,
) -> str:
    """Atomically reserve destination via ``O_CREAT | O_EXCL``, copy, verify size, then unlink."""
    stem, ext = os.path.splitext(dest)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    src_size = os.path.getsize(src)

    attempt = start_attempt
    while True:
        candidate = dest if attempt == 0 else f"{stem} ({attempt}){ext}"
        try:
            fd = os.open(candidate, flags, 0o666)
        except FileExistsError:
            if not allow_rename:
                raise
            attempt += 1
            continue

        try:
            with os.fdopen(fd, "wb") as dst_fh:
                fd = -1
                with open(src, "rb") as src_fh:
                    shutil.copyfileobj(src_fh, dst_fh, length=1024 * 1024)
                    dst_fh.flush()
                    os.fsync(dst_fh.fileno())
            try:
                shutil.copystat(src, candidate)
            except OSError:
                # Best-effort metadata preservation (FAT32/exFAT may reject some attributes).
                pass
            dst_size = os.path.getsize(candidate)
            if dst_size != src_size:
                raise OSError(
                    f"Size verification failed after copy: src={src_size}, dest={dst_size}"
                )
        except BaseException:
            if fd != -1:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.unlink(candidate)
            except OSError:
                pass
            raise

        try:
            os.unlink(src)
        except OSError:
            try:
                os.unlink(candidate)
            except OSError:
                pass
            raise
        return candidate


def _pick_free_dest(dest: str) -> str:
    """Return *dest* or the first non-existent ``stem (n).ext`` variant."""
    stem, ext = os.path.splitext(dest)
    attempt = 0
    while True:
        candidate = dest if attempt == 0 else f"{stem} ({attempt}){ext}"
        if not os.path.lexists(candidate):
            return candidate
        attempt += 1


def _move_without_overwrite(src: str, dest: str, *, allow_rename: bool = True) -> str:
    """Move *src* to *dest* without ever overwriting an existing file.

    Never calls ``os.replace`` or overwriting POSIX ``os.rename``.
    Uses ``os.link`` + ``os.unlink`` on same-volume filesystems that support
    hard links, and falls back to ``os.open(..., O_CREAT | O_EXCL)`` + copy +
    size verification + ``os.unlink`` on filesystems without hard links
    (exFAT/FAT32) or cross-device moves (``EXDEV``).
    """
    parent = os.path.dirname(os.path.abspath(dest))
    if parent:
        os.makedirs(parent, exist_ok=True)

    stem, ext = os.path.splitext(dest)
    attempt = 0
    while True:
        candidate = dest if attempt == 0 else f"{stem} ({attempt}){ext}"
        if os.path.lexists(candidate):
            if not allow_rename:
                raise FileExistsError(errno.EEXIST, "Destination already exists", candidate)
            attempt += 1
            continue

        try:
            os.link(src, candidate)
        except FileExistsError:
            if not allow_rename:
                raise
            attempt += 1
            continue
        except OSError as exc:
            if _is_link_fallback_error(exc):
                return _copy_verify_unlink(
                    src, dest, start_attempt=attempt, allow_rename=allow_rename
                )
            raise

        try:
            os.unlink(src)
        except OSError:
            try:
                os.unlink(candidate)
            except OSError:
                pass
            raise
        return candidate


def _append_manifest_row(
    quarantine_root: str,
    *,
    timestamp: str,
    batch_id: int,
    group_key: str,
    source_path: str,
    dest_path: str,
    size_bytes: int,
    status: str,
) -> str | None:
    """Append one row to ``applied_log.csv``, falling back if locked (e.g. Excel).

    Returns a warning message if the primary manifest could not be written,
    never raising ``OSError`` so an already-moved file's SQLite ledger stays intact.
    """
    row = [timestamp, batch_id, group_key, source_path, dest_path, size_bytes, status]
    candidates = [
        os.path.join(quarantine_root, MANIFEST_FILENAME),
        os.path.join(quarantine_root, f"applied_log_batch_{batch_id}.csv"),
    ]
    last_exc: OSError | None = None
    for idx, manifest_path in enumerate(candidates):
        try:
            os.makedirs(quarantine_root, exist_ok=True)
            needs_header = not os.path.exists(manifest_path) or os.path.getsize(manifest_path) == 0
            with open(manifest_path, "a", encoding="utf-8", newline="") as fh:
                writer = csv.writer(fh)
                if needs_header:
                    writer.writerow(MANIFEST_HEADER)
                writer.writerow(row)
                fh.flush()
            if idx > 0:
                return f"Primary applied_log.csv was locked; logged to {os.path.basename(manifest_path)}."
            return None
        except OSError as exc:
            last_exc = exc
            log.warning("could not write manifest %s: %s", manifest_path, exc)
    return (
        f"Could not write CSV manifest ({last_exc}); undo history is still saved in the database."
    )


def _parse_members_json(raw: str | None) -> list[dict]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if isinstance(parsed, list):
        return [m for m in parsed if isinstance(m, dict) and m.get("path")]
    return []


def _split_pipe_paths(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [p.strip() for p in raw.split(" | ") if p.strip()]


def _lookup_file_meta(conn: sqlite3.Connection, paths: set[str]) -> dict[str, dict]:
    lookup: dict[str, dict] = {}
    path_list = list(paths)
    chunk_size = 500
    for i in range(0, len(path_list), chunk_size):
        chunk = path_list[i : i + chunk_size]
        placeholders = ",".join("?" * len(chunk))
        rows = conn.execute(
            f"SELECT path, drive_label, size_bytes, mtime FROM files WHERE path IN ({placeholders})",
            chunk,
        ).fetchall()
        for r in rows:
            lookup[r["path"]] = {
                "drive_label": r["drive_label"] or "",
                "size_bytes": r["size_bytes"],
                "mtime": r["mtime"],
            }
    return lookup


def _extract_group_from_report_row(
    row: sqlite3.Row,
    *,
    decision_keep_path: str | None = None,
    exact_only: bool = False,
    max_distance: int | None = None,
) -> dict | None:
    """Build a raw planned group entry from a ``report`` row (or None if skipped)."""
    match_type = row["match_type"] or "exact"
    members = _parse_members_json(row["members_json"])
    member_by_path = {m["path"]: m for m in members}

    if members:
        member_paths = [m["path"] for m in members]
    else:
        rec_keep = row["recommended_keep"] or ""
        rec_remove = _split_pipe_paths(row["recommended_remove"])
        all_p = _split_pipe_paths(row["all_paths"])
        member_paths = all_p if all_p else ([rec_keep] + rec_remove if rec_keep else rec_remove)

    if exact_only:
        if match_type == "exact":
            keep_path = (
                decision_keep_path
                if (decision_keep_path and decision_keep_path in member_paths)
                else (row["recommended_keep"] or "")
            )
            if members:
                remove_paths = [p for p in member_paths if p != keep_path]
            else:
                remove_paths = _split_pipe_paths(row["recommended_remove"])
            if not remove_paths:
                return None
            return {
                "group_key": row["group_key"] or reportphase.compute_group_key(member_paths),
                "match_type": "exact",
                "keep_path": keep_path,
                "remove_paths": remove_paths,
                "exact_remove_set": set(remove_paths),
                "member_by_path": member_by_path,
            }

        # For near rows in exact_only mode, only include exact copies absorbed
        # into the near row (never unreviewed near-duplicate comparisons).
        keep_path = (
            decision_keep_path
            if (decision_keep_path and decision_keep_path in member_paths)
            else (row["recommended_keep"] or "")
        )
        absorbed_exact = [
            m["path"] for m in members if m.get("is_exact_remove") and m["path"] != keep_path
        ]
        if not absorbed_exact:
            return None
        return {
            "group_key": row["group_key"] or reportphase.compute_group_key(member_paths),
            "match_type": "exact",
            "keep_path": keep_path,
            "remove_paths": absorbed_exact,
            "exact_remove_set": set(absorbed_exact),
            "member_by_path": member_by_path,
        }

    # Approved mode: honor decision_keep_path if set and valid in members.
    rec_keep = row["recommended_keep"] or ""
    swapped = bool(
        decision_keep_path and decision_keep_path in member_paths and decision_keep_path != rec_keep
    )
    if decision_keep_path and decision_keep_path in member_paths:
        keep_path = decision_keep_path
        if match_type == "near" and swapped and members and max_distance is not None:
            # Re-verify pHash distance directly against the newly chosen keeper
            # so chained photos beyond max_distance are never marked for removal.
            verified = reportphase.filter_removals_by_distance(members, keep_path, max_distance)
            remove_paths = [m["path"] for m in verified]
        else:
            remove_paths = [p for p in member_paths if p != keep_path]
    else:
        keep_path = rec_keep
        if members:
            remove_paths = [p for p in member_paths if p != keep_path]
        else:
            remove_paths = _split_pipe_paths(row["recommended_remove"])

    if not remove_paths:
        return None

    if match_type == "exact":
        exact_set = set(remove_paths)
    else:
        exact_set = {
            p for p in remove_paths if member_by_path.get(p, {}).get("is_exact_remove", False)
        }

    return {
        "group_key": row["group_key"] or reportphase.compute_group_key(member_paths),
        "match_type": match_type,
        "keep_path": keep_path,
        "remove_paths": remove_paths,
        "exact_remove_set": exact_set,
        "member_by_path": member_by_path,
    }


def _active_quarantined_sources(conn: sqlite3.Connection) -> set[str]:
    """Normalized source paths currently sitting in an un-undone quarantine batch."""
    rows = conn.execute(
        "SELECT m.source_path "
        "FROM quarantine_moves m "
        "INNER JOIN quarantine_batches b ON b.batch_id = m.batch_id "
        "WHERE b.undone_at IS NULL AND m.status IN ('moved', 'moving')"
    ).fetchall()
    return {os.path.normcase(os.path.abspath(r["source_path"])) for r in rows if r["source_path"]}


def _source_root_from_quarantine_dest(dest_path: str) -> str | None:
    """Return the source root folder above ``_duplicates_review`` for *dest_path*."""
    abs_dest = os.path.abspath(dest_path)
    parts = Path(abs_dest).parts
    for idx in range(len(parts) - 1, -1, -1):
        if parts[idx] == QUARANTINE_DIR_NAME:
            if idx == 0:
                return None
            return str(Path(*parts[:idx]))
    return None


def plan_quarantine(
    conn: sqlite3.Connection,
    *,
    mode: str = "approved",
    report_csv: str | os.PathLike[str] | None = None,
) -> dict:
    """Build a structured quarantine plan without touching any files on disk.

    Modes:
      - ``"approved"``: ``report`` rows joined with ``group_decisions`` where
        ``status == 'approved'``.
      - ``"exact_only"``: ``report`` rows where ``match_type == 'exact'`` plus
        any exact copies absorbed into ``near`` rows.
      - ``"csv"``: hand-reviewed CSV with ``recommended_keep`` and
        ``recommended_remove`` (`` | ``-separated) columns.
    """
    if mode not in VALID_MODES:
        raise ValueError(f"unknown quarantine mode: {mode!r}")
    if mode == "csv" and not report_csv:
        raise ValueError("report_csv is required when mode='csv'")

    raw_groups: list[dict] = []
    skipped_groups = 0
    explicitly_skipped_groups = 0
    unreviewed_groups = 0

    settings = db.get_settings(conn)
    max_distance = settings["similarity_distance"]

    if mode == "approved":
        total_report_groups = conn.execute("SELECT COUNT(*) FROM report").fetchone()[0]
        explicitly_skipped_groups = conn.execute(
            "SELECT COUNT(*) FROM report r "
            "INNER JOIN group_decisions d ON d.group_key = r.group_key "
            "WHERE d.status = 'skipped'"
        ).fetchone()[0]
        active_moved = _active_quarantined_sources(conn)
        rows = conn.execute(
            "SELECT r.*, d.keep_path AS decision_keep_path "
            "FROM report r "
            "INNER JOIN group_decisions d ON d.group_key = r.group_key "
            "WHERE d.status = 'approved' "
            "ORDER BY r.wasted_bytes DESC, r.group_id ASC"
        ).fetchall()
        approved_group_count = 0
        for r in rows:
            entry = _extract_group_from_report_row(
                r,
                decision_keep_path=r["decision_keep_path"],
                exact_only=False,
                max_distance=max_distance,
            )
            if entry is None:
                continue
            approved_group_count += 1
            remaining_paths = [
                p
                for p in entry["remove_paths"]
                if not (
                    os.path.normcase(os.path.abspath(p)) in active_moved and not os.path.exists(p)
                )
            ]
            if not remaining_paths:
                continue
            entry["remove_paths"] = remaining_paths
            entry["exact_remove_set"] = entry["exact_remove_set"] & set(remaining_paths)
            raw_groups.append(entry)
        skipped_groups = max(0, total_report_groups - approved_group_count)
        unreviewed_groups = max(
            0, total_report_groups - approved_group_count - explicitly_skipped_groups
        )

    elif mode == "exact_only":
        rows = conn.execute(
            "SELECT r.*, d.status AS decision_status, d.keep_path AS decision_keep_path "
            "FROM report r "
            "LEFT JOIN group_decisions d ON d.group_key = r.group_key "
            "ORDER BY r.wasted_bytes DESC, r.group_id ASC"
        ).fetchall()
        for r in rows:
            if r["decision_status"] == "skipped":
                skipped_groups += 1
                continue
            entry = _extract_group_from_report_row(
                r,
                decision_keep_path=r["decision_keep_path"],
                exact_only=True,
                max_distance=max_distance,
            )
            if entry is not None:
                raw_groups.append(entry)
            else:
                skipped_groups += 1

    else:  # mode == "csv"
        with open(report_csv, encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            fieldnames = set(reader.fieldnames or [])
            if not {"recommended_keep", "recommended_remove"}.issubset(fieldnames):
                raise ValueError(
                    "CSV must contain 'recommended_keep' and 'recommended_remove' columns"
                )
            for row in reader:
                keep_path = (row.get("recommended_keep") or "").strip()
                remove_paths = _split_pipe_paths(row.get("recommended_remove"))
                if not remove_paths:
                    skipped_groups += 1
                    continue
                match_type = (row.get("match_type") or "exact").strip().lower() or "exact"
                all_paths = _split_pipe_paths(row.get("all_paths"))
                if not all_paths:
                    all_paths = ([keep_path] if keep_path else []) + remove_paths
                group_key = (row.get("group_key") or "").strip() or reportphase.compute_group_key(
                    all_paths
                )
                exact_set = set(remove_paths) if match_type == "exact" else set()
                raw_groups.append(
                    {
                        "group_key": group_key,
                        "match_type": match_type,
                        "keep_path": keep_path,
                        "remove_paths": remove_paths,
                        "exact_remove_set": exact_set,
                        "member_by_path": {},
                    }
                )

    all_remove_paths = {p for g in raw_groups for p in g["remove_paths"]}
    file_meta = _lookup_file_meta(conn, all_remove_paths)
    root_cache: dict[tuple[str, str], str] = {}

    groups_out: list[dict] = []
    quarantine_roots: set[str] = set()
    total_files = 0
    total_bytes = 0
    exact_groups = 0
    exact_files = 0
    exact_bytes = 0
    similar_groups = 0
    similar_files = 0
    similar_bytes = 0

    for g in raw_groups:
        remove_paths = g["remove_paths"]
        exact_set = g["exact_remove_set"]
        member_by_path = g["member_by_path"]

        g_exact_count = 0
        g_similar_count = 0

        for src in remove_paths:
            m_info = member_by_path.get(src) or {}
            db_info = file_meta.get(src) or {}
            size = m_info.get("size_bytes")
            if size is None:
                size = db_info.get("size_bytes")
            if size is None:
                try:
                    size = os.path.getsize(src)
                except OSError:
                    size = 0
            size = int(size or 0)

            drive_label = m_info.get("drive_label") or db_info.get("drive_label") or ""
            cache_key = (drive_label, os.path.dirname(os.path.abspath(src)))
            if cache_key not in root_cache:
                root_cache[cache_key] = resolve_source_root(conn, drive_label, src)
            q_root, _ = _quarantine_dest(src, root_cache[cache_key])
            quarantine_roots.add(q_root)

            total_files += 1
            total_bytes += size
            if src in exact_set:
                g_exact_count += 1
                exact_files += 1
                exact_bytes += size
            else:
                g_similar_count += 1
                similar_files += 1
                similar_bytes += size

        if g_similar_count > 0:
            similar_groups += 1
        elif g_exact_count > 0:
            exact_groups += 1

        groups_out.append(
            {
                "group_key": g["group_key"],
                "match_type": g["match_type"],
                "keep_path": g["keep_path"],
                "remove_paths": remove_paths,
                "exact_count": g_exact_count,
                "similar_count": g_similar_count,
                "member_stats": {
                    p: {
                        "drive_label": m.get("drive_label") or "",
                        "size_bytes": m.get("size_bytes"),
                        "mtime": m.get("mtime"),
                    }
                    for p, m in member_by_path.items()
                },
            }
        )

    return {
        "mode": mode,
        "groups": groups_out,
        "total_files": total_files,
        "total_bytes": total_bytes,
        "quarantine_roots": sorted(quarantine_roots),
        "breakdown": {
            "exact_groups": exact_groups,
            "exact_files": exact_files,
            "exact_bytes": exact_bytes,
            "similar_groups": similar_groups,
            "similar_files": similar_files,
            "similar_bytes": similar_bytes,
            "skipped_groups": skipped_groups,
            "explicitly_skipped_groups": explicitly_skipped_groups,
            "unreviewed_groups": unreviewed_groups,
        },
    }


def apply_quarantine(
    conn: sqlite3.Connection,
    *,
    mode: str = "approved",
    report_csv: str | os.PathLike[str] | None = None,
    dry_run: bool = False,
) -> dict:
    """Safely quarantine planned duplicate files into ``_duplicates_review/``."""
    plan = plan_quarantine(conn, mode=mode, report_csv=report_csv)

    all_paths = {p for g in plan["groups"] for p in [g["keep_path"], *g["remove_paths"]] if p}
    file_meta = _lookup_file_meta(conn, all_paths)

    batch_id: int | None = None
    moved = 0
    would_move = 0
    skipped = 0
    errors = 0
    total_bytes = 0
    used_quarantine_roots: set[str] = set()
    manifest_warnings: list[str] = []
    details: list[dict] = []
    seen_dry_run_paths: set[str] = set()

    for group in plan["groups"]:
        group_key = group["group_key"]
        keep_path = group["keep_path"]
        remove_paths = group["remove_paths"]
        member_stats = group.get("member_stats") or {}

        # Safety check 1a: keeper must not appear in remove_paths.
        abs_keep = os.path.abspath(keep_path) if keep_path else ""
        if abs_keep and any(os.path.abspath(p) == abs_keep for p in remove_paths):
            log.warning(
                "skipping group %s: keeper %s is also in remove list",
                group_key,
                keep_path,
            )
            for src in remove_paths:
                skipped += 1
                details.append(
                    {
                        "group_key": group_key,
                        "source_path": src,
                        "dest_path": None,
                        "size_bytes": 0,
                        "status": "skipped_keeper_in_remove",
                    }
                )
            continue

        # Safety check 1b: keeper must exist on disk and match its reviewed snapshot.
        if not keep_path or not os.path.isfile(keep_path):
            log.warning(
                "skipping group %s: keeper is missing on disk (%s)",
                group_key,
                keep_path,
            )
            for src in remove_paths:
                skipped += 1
                details.append(
                    {
                        "group_key": group_key,
                        "source_path": src,
                        "dest_path": None,
                        "size_bytes": 0,
                        "status": "skipped_missing_keeper",
                    }
                )
            continue

        keep_recorded = member_stats.get(keep_path) or file_meta.get(keep_path)
        if keep_recorded is not None:
            try:
                kst = os.stat(keep_path)
            except OSError:
                kst = None
            k_rec_size = keep_recorded.get("size_bytes")
            k_rec_mtime = keep_recorded.get("mtime")
            k_changed = kst is None or (
                (k_rec_size is not None and kst.st_size != k_rec_size)
                or (
                    k_rec_mtime is not None
                    and abs(kst.st_mtime - k_rec_mtime) > MTIME_TOLERANCE_SECONDS
                )
            )
            if k_changed:
                log.warning(
                    "skipping group %s: keeper %s changed since review", group_key, keep_path
                )
                for src in remove_paths:
                    skipped += 1
                    details.append(
                        {
                            "group_key": group_key,
                            "source_path": src,
                            "dest_path": None,
                            "size_bytes": 0,
                            "status": "skipped_modified_keeper",
                        }
                    )
                continue

        for src in remove_paths:
            # Safety check 2a: source must still exist on disk (idempotent double-apply).
            if not os.path.isfile(src):
                skipped += 1
                details.append(
                    {
                        "group_key": group_key,
                        "source_path": src,
                        "dest_path": None,
                        "size_bytes": 0,
                        "status": "skipped_missing",
                    }
                )
                continue

            if dry_run:
                norm_src = os.path.normcase(os.path.abspath(src))
                if norm_src in seen_dry_run_paths:
                    skipped += 1
                    details.append(
                        {
                            "group_key": group_key,
                            "source_path": src,
                            "dest_path": None,
                            "size_bytes": 0,
                            "status": "skipped_missing",
                        }
                    )
                    continue

            # Safety check 2b: never move a file that is the same underlying file as keeper.
            try:
                is_same = os.path.samefile(src, keep_path)
            except OSError:
                skipped += 1
                details.append(
                    {
                        "group_key": group_key,
                        "source_path": src,
                        "dest_path": None,
                        "size_bytes": 0,
                        "status": "skipped_missing_keeper",
                    }
                )
                continue

            if is_same:
                log.warning(
                    "skipping %s: samefile as keeper %s (group %s)",
                    src,
                    keep_path,
                    group_key,
                )
                skipped += 1
                details.append(
                    {
                        "group_key": group_key,
                        "source_path": src,
                        "dest_path": None,
                        "size_bytes": 0,
                        "status": "skipped_samefile",
                    }
                )
                continue

            # Safety check 2c: verify file has not changed since scan.
            try:
                st = os.stat(src)
            except OSError as exc:
                log.warning("cannot stat %s: %s", src, exc)
                errors += 1
                details.append(
                    {
                        "group_key": group_key,
                        "source_path": src,
                        "dest_path": None,
                        "size_bytes": 0,
                        "status": "error",
                        "error": str(exc),
                    }
                )
                continue

            # Prefer the reviewed members_json snapshot over current `files` so a
            # partial rescan after replacing a file cannot bypass modification checks.
            recorded = member_stats.get(src) or file_meta.get(src)
            if recorded is not None:
                rec_size = recorded.get("size_bytes")
                rec_mtime = recorded.get("mtime")
                size_changed = rec_size is not None and st.st_size != rec_size
                mtime_changed = (
                    rec_mtime is not None and abs(st.st_mtime - rec_mtime) > MTIME_TOLERANCE_SECONDS
                )
                if size_changed or mtime_changed:
                    log.warning(
                        "skipping %s: modified since scan (recorded size=%s mtime=%s, "
                        "current size=%s mtime=%s)",
                        src,
                        rec_size,
                        rec_mtime,
                        st.st_size,
                        st.st_mtime,
                    )
                    skipped += 1
                    details.append(
                        {
                            "group_key": group_key,
                            "source_path": src,
                            "dest_path": None,
                            "size_bytes": st.st_size,
                            "status": "skipped_modified",
                        }
                    )
                    continue

            drive_label = recorded["drive_label"] if recorded is not None else ""
            root = resolve_source_root(conn, drive_label, src)
            q_root, dest = _quarantine_dest(src, root)

            if dry_run:
                seen_dry_run_paths.add(os.path.normcase(os.path.abspath(src)))
                used_quarantine_roots.add(q_root)
                would_move += 1
                total_bytes += st.st_size
                details.append(
                    {
                        "group_key": group_key,
                        "source_path": src,
                        "dest_path": dest,
                        "size_bytes": st.st_size,
                        "status": "would_move",
                    }
                )
                continue

            # Final pre-move keeper liveness guard.
            if not os.path.isfile(keep_path):
                skipped += 1
                details.append(
                    {
                        "group_key": group_key,
                        "source_path": src,
                        "dest_path": None,
                        "size_bytes": st.st_size,
                        "status": "skipped_missing_keeper",
                    }
                )
                continue

            ts = _utc_now_iso()
            if batch_id is None:
                cur = conn.execute(
                    "INSERT INTO quarantine_batches "
                    "(created_at, quarantine_root, file_count, total_bytes, undone_at) "
                    "VALUES (?, ?, ?, ?, NULL)",
                    (ts, q_root, 0, 0),
                )
                batch_id = cur.lastrowid

            # Log move intent with the collision-resolved destination BEFORE moving
            # so a crash mid-move never loses undo history.
            planned_dest = _pick_free_dest(dest)
            move_cur = conn.execute(
                "INSERT INTO quarantine_moves "
                "(batch_id, group_key, source_path, dest_path, size_bytes, status, error) "
                "VALUES (?, ?, ?, ?, ?, 'moving', NULL)",
                (batch_id, group_key, src, planned_dest, st.st_size),
            )
            move_id = move_cur.lastrowid
            conn.commit()

            try:
                actual_dest = _move_without_overwrite(src, planned_dest, allow_rename=True)
            except OSError as exc:
                log.warning("failed to move %s -> %s: %s", src, planned_dest, exc)
                conn.execute(
                    "UPDATE quarantine_moves SET status = 'error', error = ? WHERE id = ?",
                    (str(exc), move_id),
                )
                conn.commit()
                errors += 1
                details.append(
                    {
                        "group_key": group_key,
                        "source_path": src,
                        "dest_path": planned_dest,
                        "size_bytes": st.st_size,
                        "status": "error",
                        "error": str(exc),
                    }
                )
                continue

            used_quarantine_roots.add(q_root)
            moved += 1
            total_bytes += st.st_size

            roots_label = "; ".join(sorted(used_quarantine_roots))
            conn.execute(
                "UPDATE quarantine_moves SET dest_path = ?, status = 'moved' WHERE id = ?",
                (actual_dest, move_id),
            )
            conn.execute(
                "UPDATE quarantine_batches "
                "SET quarantine_root = ?, file_count = ?, total_bytes = ? "
                "WHERE batch_id = ?",
                (roots_label, moved, total_bytes, batch_id),
            )
            conn.commit()

            warn = _append_manifest_row(
                q_root,
                timestamp=ts,
                batch_id=batch_id,
                group_key=group_key,
                source_path=src,
                dest_path=actual_dest,
                size_bytes=st.st_size,
                status="moved",
            )
            if warn and warn not in manifest_warnings:
                manifest_warnings.append(warn)

            details.append(
                {
                    "group_key": group_key,
                    "source_path": src,
                    "dest_path": actual_dest,
                    "size_bytes": st.st_size,
                    "status": "moved",
                }
            )

    if batch_id is not None and moved == 0:
        conn.execute("DELETE FROM quarantine_moves WHERE batch_id = ?", (batch_id,))
        conn.execute("DELETE FROM quarantine_batches WHERE batch_id = ?", (batch_id,))
        conn.commit()
        batch_id = None

    return {
        "batch_id": batch_id,
        "dry_run": dry_run,
        "moved": moved,
        "would_move": would_move,
        "skipped": skipped,
        "errors": errors,
        "total_bytes": total_bytes,
        "quarantine_roots": sorted(used_quarantine_roots),
        "manifest_warnings": manifest_warnings,
        "details": details,
    }


def _cleanup_empty_quarantine_dirs(dest_path: str) -> None:
    """Remove empty parent subdirectories inside ``_duplicates_review`` (best effort).

    Never deletes directories outside ``_duplicates_review`` and never deletes
    ``_duplicates_review`` if ``applied_log.csv`` or any other file remains.
    """
    current = os.path.dirname(os.path.abspath(dest_path))
    parts = Path(current).parts
    if QUARANTINE_DIR_NAME not in parts:
        return

    while True:
        name = os.path.basename(current)
        try:
            os.rmdir(current)
        except OSError:
            break
        if name == QUARANTINE_DIR_NAME:
            break
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent


def undo_batch(
    conn: sqlite3.Connection,
    batch_id: int | None = None,
    *,
    dry_run: bool = False,
) -> dict:
    """Restore files quarantined in *batch_id* (or the latest non-undone batch).

    Never overwrites a file that now occupies ``source_path``: any conflict is
    skipped cleanly, recorded as ``undo_conflict``, and kept safe in quarantine.
    If the drive/root containing the batch is unreachable, stops immediately
    without modifying any rows so Undo remains available once reconnected.
    """
    if batch_id is None:
        row = conn.execute(
            "SELECT batch_id FROM quarantine_batches "
            "WHERE undone_at IS NULL ORDER BY batch_id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return {
                "batch_id": None,
                "restored": 0,
                "would_restore": 0,
                "conflicts": 0,
                "size_mismatches": 0,
                "missing": 0,
                "errors": 0,
                "fully_undone": True,
                "drive_disconnected": False,
                "details": [],
            }
        batch_id = int(row["batch_id"])
    else:
        exists = conn.execute(
            "SELECT batch_id FROM quarantine_batches WHERE batch_id = ?", (batch_id,)
        ).fetchone()
        if exists is None:
            raise ValueError(f"Quarantine batch {batch_id} not found")

    moves = conn.execute(
        "SELECT id, group_key, source_path, dest_path, size_bytes, status "
        "FROM quarantine_moves "
        "WHERE batch_id = ? AND status IN ('moved', 'moving', 'undo_conflict', 'undo_missing') "
        "ORDER BY id DESC",
        (batch_id,),
    ).fetchall()

    # Preflight drive/root reachability before touching any row or marking missing.
    checked_roots: set[str] = set()
    for m in moves:
        src_root = _source_root_from_quarantine_dest(m["dest_path"])
        if src_root and src_root not in checked_roots:
            checked_roots.add(src_root)
            if not os.path.isdir(src_root):
                msg = (
                    f"Couldn't reach {src_root} because the drive or folder is disconnected. "
                    "Plug it back in and click Undo again — your files are still safe."
                )
                log.warning("undo_batch(%s) aborted: %s", batch_id, msg)
                return {
                    "batch_id": batch_id,
                    "restored": 0,
                    "would_restore": 0,
                    "conflicts": 0,
                    "size_mismatches": 0,
                    "missing": 0,
                    "errors": 0,
                    "fully_undone": False,
                    "drive_disconnected": True,
                    "disconnected_root": src_root,
                    "error": msg,
                    "details": [],
                }

    restored = 0
    would_restore = 0
    conflicts = 0
    size_mismatches = 0
    missing = 0
    errors = 0
    details: list[dict] = []

    for m in moves:
        move_id = m["id"]
        group_key = m["group_key"]
        source_path = m["source_path"]
        dest_path = m["dest_path"]
        raw_size_bytes = m["size_bytes"]
        size_bytes = int(raw_size_bytes) if raw_size_bytes is not None else 0
        move_status = m["status"]

        # Crash recovery for interrupted 'moving' rows:
        if move_status == "moving":
            src_exists = os.path.lexists(source_path)
            dst_exists = os.path.isfile(dest_path)
            if src_exists and not dst_exists:
                if dry_run:
                    details.append(
                        {
                            "move_id": move_id,
                            "group_key": group_key,
                            "source_path": source_path,
                            "dest_path": dest_path,
                            "size_bytes": size_bytes,
                            "status": "already_at_source",
                        }
                    )
                    continue
                conn.execute(
                    "UPDATE quarantine_moves SET status = 'undone', error = NULL WHERE id = ?",
                    (move_id,),
                )
                conn.commit()
                details.append(
                    {
                        "move_id": move_id,
                        "group_key": group_key,
                        "source_path": source_path,
                        "dest_path": dest_path,
                        "size_bytes": size_bytes,
                        "status": "undone",
                    }
                )
                continue
            # Crash between os.link(src, dst) and os.unlink(src): both point to the same inode.
            if src_exists and dst_exists:
                try:
                    is_same = os.path.samefile(source_path, dest_path)
                except OSError:
                    is_same = False
                if is_same:
                    if dry_run:
                        would_restore += 1
                        details.append(
                            {
                                "move_id": move_id,
                                "group_key": group_key,
                                "source_path": source_path,
                                "dest_path": dest_path,
                                "size_bytes": size_bytes,
                                "status": "would_restore",
                            }
                        )
                        continue
                    try:
                        os.unlink(dest_path)
                        _cleanup_empty_quarantine_dirs(dest_path)
                        conn.execute(
                            "UPDATE quarantine_moves SET status = 'undone', error = NULL "
                            "WHERE id = ?",
                            (move_id,),
                        )
                        conn.commit()
                        details.append(
                            {
                                "move_id": move_id,
                                "group_key": group_key,
                                "source_path": source_path,
                                "dest_path": dest_path,
                                "size_bytes": size_bytes,
                                "status": "undone",
                            }
                        )
                        continue
                    except OSError:
                        pass

        if os.path.lexists(source_path):
            msg = f"Cannot restore {dest_path}: a file already exists at {source_path}"
            log.warning(msg)
            conflicts += 1
            if not dry_run:
                conn.execute(
                    "UPDATE quarantine_moves SET status = 'undo_conflict', error = ? WHERE id = ?",
                    (msg, move_id),
                )
                conn.commit()
            details.append(
                {
                    "move_id": move_id,
                    "group_key": group_key,
                    "source_path": source_path,
                    "dest_path": dest_path,
                    "size_bytes": size_bytes,
                    "status": "undo_conflict",
                    "error": msg,
                }
            )
            continue

        if not os.path.isfile(dest_path):
            msg = f"Quarantined file is missing: {dest_path}"
            log.warning(msg)
            missing += 1
            if not dry_run:
                conn.execute(
                    "UPDATE quarantine_moves SET status = 'undo_missing', error = ? WHERE id = ?",
                    (msg, move_id),
                )
                conn.commit()
            details.append(
                {
                    "move_id": move_id,
                    "group_key": group_key,
                    "source_path": source_path,
                    "dest_path": dest_path,
                    "size_bytes": size_bytes,
                    "status": "undo_missing",
                    "error": msg,
                }
            )
            continue

        # Always verify file size matches recorded size_bytes (including 0-byte files)
        # before restoring — protects first and repeated Undo retries on tampered files.
        if raw_size_bytes is not None or move_status == "moving":
            try:
                actual_size = os.path.getsize(dest_path)
            except OSError:
                actual_size = -1
            if raw_size_bytes is None or actual_size != size_bytes:
                msg = (
                    f"Cannot auto-restore {dest_path}: "
                    f"size mismatch ({actual_size} vs {raw_size_bytes})"
                )
                log.warning(msg)
                conflicts += 1
                size_mismatches += 1
                if not dry_run:
                    conn.execute(
                        "UPDATE quarantine_moves SET status = 'undo_conflict', error = ? "
                        "WHERE id = ?",
                        (msg, move_id),
                    )
                    conn.commit()
                details.append(
                    {
                        "move_id": move_id,
                        "group_key": group_key,
                        "source_path": source_path,
                        "dest_path": dest_path,
                        "size_bytes": size_bytes,
                        "status": "undo_conflict",
                        "error": msg,
                    }
                )
                continue

        if dry_run:
            would_restore += 1
            details.append(
                {
                    "move_id": move_id,
                    "group_key": group_key,
                    "source_path": source_path,
                    "dest_path": dest_path,
                    "size_bytes": size_bytes,
                    "status": "would_restore",
                }
            )
            continue

        try:
            _move_without_overwrite(dest_path, source_path, allow_rename=False)
        except FileExistsError:
            msg = f"Cannot restore {dest_path}: a file appeared at {source_path}"
            log.warning(msg)
            conflicts += 1
            conn.execute(
                "UPDATE quarantine_moves SET status = 'undo_conflict', error = ? WHERE id = ?",
                (msg, move_id),
            )
            conn.commit()
            details.append(
                {
                    "move_id": move_id,
                    "group_key": group_key,
                    "source_path": source_path,
                    "dest_path": dest_path,
                    "size_bytes": size_bytes,
                    "status": "undo_conflict",
                    "error": msg,
                }
            )
            continue
        except OSError as exc:
            msg = f"Failed to restore {dest_path} -> {source_path}: {exc}"
            log.warning(msg)
            errors += 1
            conn.execute(
                "UPDATE quarantine_moves SET error = ? WHERE id = ?",
                (msg, move_id),
            )
            conn.commit()
            details.append(
                {
                    "move_id": move_id,
                    "group_key": group_key,
                    "source_path": source_path,
                    "dest_path": dest_path,
                    "size_bytes": size_bytes,
                    "status": "error",
                    "error": msg,
                }
            )
            continue

        restored += 1
        conn.execute(
            "UPDATE quarantine_moves SET status = 'undone', error = NULL WHERE id = ?",
            (move_id,),
        )
        conn.commit()
        _cleanup_empty_quarantine_dirs(dest_path)
        details.append(
            {
                "move_id": move_id,
                "group_key": group_key,
                "source_path": source_path,
                "dest_path": dest_path,
                "size_bytes": size_bytes,
                "status": "undone",
            }
        )

    if dry_run:
        return {
            "batch_id": batch_id,
            "restored": 0,
            "would_restore": would_restore,
            "conflicts": conflicts,
            "size_mismatches": size_mismatches,
            "missing": missing,
            "errors": errors,
            "fully_undone": False,
            "drive_disconnected": False,
            "details": details,
        }

    remaining = conn.execute(
        "SELECT COUNT(*) FROM quarantine_moves "
        "WHERE batch_id = ? AND status IN ('moved', 'moving', 'undo_conflict', 'undo_missing')",
        (batch_id,),
    ).fetchone()[0]

    fully_undone = remaining == 0 and missing == 0 and conflicts == 0 and errors == 0
    if fully_undone:
        conn.execute(
            "UPDATE quarantine_batches SET undone_at = ? WHERE batch_id = ?",
            (_utc_now_iso(), batch_id),
        )
        conn.commit()

    return {
        "batch_id": batch_id,
        "restored": restored,
        "would_restore": 0,
        "conflicts": conflicts,
        "size_mismatches": size_mismatches,
        "missing": missing,
        "errors": errors,
        "fully_undone": fully_undone,
        "drive_disconnected": False,
        "details": details,
    }
