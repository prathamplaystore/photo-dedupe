"""Phase 5+6 — group duplicates, recommend a keeper, write the review report.

Combines Phase 2 exact-match groups and Phase 4 near-match groups into a
single report, one row per group, sorted by wasted space (spec Phase 6).
Each group gets a `recommended_keep` / `recommended_remove` annotation using
this priority order (highest wins):

1. has EXIF data
2. larger file size
3. not in a folder named like WhatsApp/Telegram/Downloads/Cache/.thumbnails
   (spec Phase 5 — these are near-certainly the redundant copy)
4. not in a generic camera-dump folder (Camera Roll/Camera Uploads/DCIM/
   Screenshots/Recovered/Unsorted/Saved Pictures/Gallery) — a copy that's
   been manually filed into a descriptively-named folder (e.g. "Graduation
   Trip") is more likely the one worth keeping than the one still sitting
   in the generic auto-upload dump
5. earlier mtime (tie-break)

This is a suggestion only, never an action — no file on disk is touched.
Read-only against `files`; the only write is to a `report` table (dropped
and rebuilt each run) plus whatever CSV path is requested on the CLI.
"""

from __future__ import annotations

import csv
import ntpath
import re

from . import hashphase, phashphase

_JUNK_FOLDER_RE = re.compile(r"(whatsapp|telegram|downloads|cache|\.thumbnails)", re.IGNORECASE)

# Immediate-parent folder names treated as generic camera-roll/auto-upload
# dumps rather than deliberate organization. Case-insensitive exact match on
# the last path component, not a substring search, so e.g. "DCIM Backups"
# (a folder someone deliberately named) doesn't get caught by "DCIM".
_GENERIC_FOLDER_NAMES = frozenset(
    {
        "camera roll",
        "camera uploads",
        "dcim",
        "screenshots",
        "screenshot",
        "recovered",
        "unsorted",
        "saved pictures",
        "gallery",
    }
)

REPORT_SCHEMA_SQL = """
CREATE TABLE report (
  group_id INTEGER PRIMARY KEY,
  match_type TEXT,
  file_count INTEGER,
  size_bytes INTEGER,
  wasted_bytes INTEGER,
  min_distance INTEGER,
  max_distance INTEGER,
  cross_drive INTEGER,
  recommended_keep TEXT,
  recommended_remove TEXT,
  all_paths TEXT
);
"""


def _in_junk_folder(path: str) -> bool:
    return bool(_JUNK_FOLDER_RE.search(path))


def _in_generic_folder(path: str) -> bool:
    parent = ntpath.basename(ntpath.dirname(path)).strip().lower()
    return parent in _GENERIC_FOLDER_NAMES


def _pick_keep(members: list[dict]) -> dict:
    """Sort *members* by the priority order in the module docstring; return the winner."""

    def sort_key(m: dict) -> tuple:
        return (
            0 if m["has_exif"] else 1,
            -m["size_bytes"],
            1 if _in_junk_folder(m["path"]) else 0,
            1 if _in_generic_folder(m["path"]) else 0,
            m["mtime"],
            m["path"],  # final tie-break, so the same files always give the same keeper
        )

    return sorted(members, key=sort_key)[0]


def _file_lookup(conn, paths: set[str]) -> dict[str, dict]:
    """Fetch size/mtime/EXIF-presence for every path referenced by a group."""
    lookup: dict[str, dict] = {}
    paths = list(paths)
    CHUNK = 500
    for i in range(0, len(paths), CHUNK):
        chunk = paths[i : i + CHUNK]
        placeholders = ",".join("?" * len(chunk))
        rows = conn.execute(
            "SELECT path, size_bytes, mtime, exif_datetime, exif_camera, exif_gps "
            f"FROM files WHERE path IN ({placeholders})",
            chunk,
        ).fetchall()
        for r in rows:
            has_exif = bool(r["exif_datetime"] or r["exif_camera"] or r["exif_gps"])
            lookup[r["path"]] = {
                "path": r["path"],
                "size_bytes": r["size_bytes"],
                "mtime": r["mtime"],
                "has_exif": has_exif,
            }
    return lookup


def build_report(conn) -> list[dict]:
    """Combine exact + near duplicate groups into the sorted review report."""
    exact_groups = hashphase.duplicate_groups(conn, exact=True)
    near_groups = phashphase.find_near_duplicates(conn)

    all_paths: set[str] = set()
    for g in exact_groups + near_groups:
        all_paths.update(g["paths"])
    lookup = _file_lookup(conn, all_paths)

    def make_row(g: dict, paths: list[str]) -> dict | None:
        members = [lookup[p] for p in paths if p in lookup]
        if len(members) < 2:
            return None  # exact duplicates only, or a file vanished from `files` since grouping
        keep = _pick_keep(members)
        remove = [m["path"] for m in members if m["path"] != keep["path"]]
        return {
            "match_type": g["match_type"],
            "file_count": len(members),
            "size_bytes": g["size_bytes"],
            "wasted_bytes": sum(lookup[p]["size_bytes"] for p in remove),
            "min_distance": g.get("min_distance"),
            "max_distance": g.get("max_distance"),
            "cross_drive": g["cross_drive"],
            "recommended_keep": keep["path"],
            "recommended_remove": remove,
            "all_paths": [m["path"] for m in members],
        }

    # Every byte-identical copy is also a pHash distance-0 match, so near
    # groups overlap the exact groups. Each file must land in exactly one row,
    # or rows contradict each other (one keeps what another removes) and
    # following all of them can remove every copy of a photo.
    #
    # 1. Exact rows settle byte-identical copies and pick a keeper.
    # 2. Near groups see each exact set as its keeper only, so they weigh
    #    *different* images. A near group that collapses to one image was
    #    just an exact set seen twice, and is dropped.
    # 3. If a near row removes an exact keeper (a better, different version
    #    exists), that exact set's copies move into the near row and the exact
    #    row goes away.
    exact_rows: dict[str, dict] = {}  # keeper path -> exact row
    canonical: dict[str, str] = {}
    for g in exact_groups:
        row = make_row(g, g["paths"])
        if row:
            exact_rows[row["recommended_keep"]] = row
            canonical.update((p, row["recommended_keep"]) for p in row["all_paths"])

    near_rows = []
    for g in near_groups:
        row = make_row(g, sorted({canonical.get(p, p) for p in g["paths"]}))
        if not row:
            continue
        for p in list(row["recommended_remove"]):
            absorbed = exact_rows.pop(p, None)
            if absorbed:
                row["recommended_remove"] += absorbed["recommended_remove"]
                row["all_paths"] += absorbed["recommended_remove"]
                row["wasted_bytes"] += absorbed["wasted_bytes"]
                row["file_count"] += len(absorbed["recommended_remove"])
                row["cross_drive"] = row["cross_drive"] or absorbed["cross_drive"]
        near_rows.append(row)

    rows = list(exact_rows.values()) + near_rows
    rows.sort(key=lambda r: r["wasted_bytes"], reverse=True)
    return rows


def save_to_db(conn, rows: list[dict]) -> None:
    """Persist the report into a `report` table, replacing any prior run."""
    conn.execute("DROP TABLE IF EXISTS report")
    conn.execute(REPORT_SCHEMA_SQL)
    conn.executemany(
        "INSERT INTO report (group_id, match_type, file_count, size_bytes, wasted_bytes, "
        "min_distance, max_distance, cross_drive, recommended_keep, recommended_remove, "
        "all_paths) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                i,
                r["match_type"],
                r["file_count"],
                r["size_bytes"],
                r["wasted_bytes"],
                r["min_distance"],
                r["max_distance"],
                int(r["cross_drive"]),
                r["recommended_keep"],
                " | ".join(r["recommended_remove"]),
                " | ".join(r["all_paths"]),
            )
            for i, r in enumerate(rows, 1)
        ],
    )
    conn.commit()


def write_csv(rows: list[dict], out_path: str) -> None:
    with open(out_path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(
            [
                "group_id",
                "match_type",
                "file_count",
                "size_bytes",
                "wasted_bytes",
                "min_distance",
                "max_distance",
                "cross_drive",
                "recommended_keep",
                "recommended_remove",
                "all_paths",
            ]
        )
        for i, r in enumerate(rows, 1):
            w.writerow(
                [
                    i,
                    r["match_type"],
                    r["file_count"],
                    r["size_bytes"],
                    r["wasted_bytes"],
                    r["min_distance"] if r["min_distance"] is not None else "",
                    r["max_distance"] if r["max_distance"] is not None else "",
                    r["cross_drive"],
                    r["recommended_keep"],
                    " | ".join(r["recommended_remove"]),
                    " | ".join(r["all_paths"]),
                ]
            )


def summarize(rows: list[dict]) -> dict:
    return {
        "groups": len(rows),
        "cross_drive_groups": sum(1 for r in rows if r["cross_drive"]),
        "redundant_files": sum(len(r["recommended_remove"]) for r in rows),
        "wasted_bytes": sum(r["wasted_bytes"] for r in rows),
    }
