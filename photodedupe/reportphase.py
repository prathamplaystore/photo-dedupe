"""Phase 5+6 — group duplicates, recommend a keeper, write the review report.

Combines Phase 2 exact-match groups and Phase 4 near-match groups into a
single report, one row per group, sorted by wasted space (spec Phase 6).
Each group gets a ``recommended_keep`` / ``recommended_remove`` annotation
using either ``keep_original`` (default) or ``keep_smaller``.

This is a suggestion only, never an action — no file on disk is touched.
Read-only against ``files``; the only write is to the ``report`` table
(replaced atomically inside a single transaction) plus any requested CSV.
"""

from __future__ import annotations

import csv
import hashlib
import json
import ntpath
import posixpath
import re
from collections.abc import Iterable

from . import db, hashphase, phashphase

_JUNK_FOLDER_RE = re.compile(r"(whatsapp|telegram|downloads|cache|\.thumbnails)", re.IGNORECASE)
_CACHE_THUMB_RE = re.compile(r"(\.thumbnails|(^|/)cache(/|$)|(^|/)thumbnails?(/|$))", re.IGNORECASE)
_TINY_THUMB_BYTES = 30_000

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

VALID_STRATEGIES = frozenset({"keep_original", "keep_smaller"})


def compute_group_key(paths: Iterable[str]) -> str:
    """Stable SHA-256 identity of a group from its exact sorted member paths."""
    joined = "\0".join(sorted(paths))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def _in_junk_folder(path: str) -> bool:
    return bool(_JUNK_FOLDER_RE.search(path))


def _is_cache_or_thumb(path: str) -> bool:
    parent = posixpath.dirname(path.replace("\\", "/"))
    return bool(_CACHE_THUMB_RE.search(parent))


def _in_generic_folder(path: str) -> bool:
    parent = ntpath.basename(ntpath.dirname(path)).strip().lower()
    return parent in _GENERIC_FOLDER_NAMES


def _pick_keep(
    members: list[dict], *, strategy: str = "keep_original", match_type: str = "exact"
) -> dict:
    """Choose the recommended keeper from *members* under *strategy*."""
    if strategy not in VALID_STRATEGIES:
        raise ValueError(f"unknown strategy: {strategy!r}")

    if strategy == "keep_smaller" and match_type == "near":

        def smaller_key(m: dict) -> tuple:
            return (
                1 if _is_cache_or_thumb(m["path"]) else 0,
                1 if m["size_bytes"] < _TINY_THUMB_BYTES else 0,
                m["size_bytes"],
                1 if _in_junk_folder(m["path"]) else 0,
                1 if _in_generic_folder(m["path"]) else 0,
                m["mtime"],
                m["path"],
            )

        return min(members, key=smaller_key)

    def original_key(m: dict) -> tuple:
        return (
            0 if m["has_exif"] else 1,
            -m["size_bytes"],
            1 if _in_junk_folder(m["path"]) else 0,
            1 if _in_generic_folder(m["path"]) else 0,
            m["mtime"],
            m["path"],  # final tie-break, so the same files always give the same keeper
        )

    return min(members, key=original_key)


def _keeper_reasons(keep: dict, others: list[dict], *, strategy: str, match_type: str) -> list[str]:
    """Plain-English reasons explaining why *keep* was chosen over *others*."""
    reasons: list[str] = []
    if not others:
        return reasons

    if strategy == "keep_smaller" and match_type == "near":
        if any(o["size_bytes"] > keep["size_bytes"] for o in others):
            reasons.append("Smaller copy to save space")
        if not _is_cache_or_thumb(keep["path"]) and any(
            _is_cache_or_thumb(o["path"]) for o in others
        ):
            reasons.append("Full photo, not a cache thumbnail")
        if not _in_junk_folder(keep["path"]) and any(_in_junk_folder(o["path"]) for o in others):
            if any(re.search(r"whatsapp", o["path"], re.IGNORECASE) for o in others):
                reasons.append("Not in WhatsApp folder")
            else:
                reasons.append("Not in a messaging or downloads folder")
        if not reasons:
            if keep["mtime"] < max(o["mtime"] for o in others):
                reasons.append("Earlier date")
            else:
                reasons.append("Kept as the primary copy")
        return reasons

    if keep["has_exif"] and any(not o["has_exif"] for o in others):
        reasons.append("Has camera date" if keep.get("exif_datetime") else "Has camera details")

    if any(keep["size_bytes"] > o["size_bytes"] for o in others):
        reasons.append("Larger file")

    if not _in_junk_folder(keep["path"]) and any(_in_junk_folder(o["path"]) for o in others):
        if any(re.search(r"whatsapp", o["path"], re.IGNORECASE) for o in others):
            reasons.append("Not in WhatsApp folder")
        else:
            reasons.append("Not in a messaging or cache folder")

    if not _in_generic_folder(keep["path"]) and any(_in_generic_folder(o["path"]) for o in others):
        reasons.append("Named folder")

    if keep["mtime"] < min(o["mtime"] for o in others) or (
        not reasons and keep["mtime"] < max(o["mtime"] for o in others)
    ):
        reasons.append("Earlier date")

    if not reasons:
        reasons.append("Kept as the primary copy")
    return reasons


def _member_cues(member: dict, members: list[dict]) -> list[str]:
    """Plain-English per-photo cues for display in the review UI."""
    cues: list[str] = []
    if member.get("exif_datetime"):
        cues.append("Has camera date")
    elif member.get("exif_camera"):
        cues.append("Has camera details")

    if len(members) >= 2:
        sizes = [m["size_bytes"] for m in members]
        max_size, min_size = max(sizes), min(sizes)
        if max_size > min_size:
            if member["size_bytes"] == max_size:
                cues.append("Larger file")
            elif member["size_bytes"] == min_size:
                cues.append("Smaller file")

    path = member["path"]
    if _is_cache_or_thumb(path):
        cues.append("Cache or thumbnail folder")
    elif re.search(r"whatsapp", path, re.IGNORECASE):
        cues.append("WhatsApp folder")
    elif re.search(r"telegram", path, re.IGNORECASE):
        cues.append("Telegram folder")
    elif re.search(r"downloads", path, re.IGNORECASE):
        cues.append("Downloads folder")
    elif _in_generic_folder(path):
        cues.append("Camera dump folder")
    else:
        cues.append("Named folder")

    return cues


def _serialize_members(
    keep: dict,
    others: list[dict],
    *,
    exact_remove_paths: set[str],
    dist_map: dict[str, int] | None = None,
) -> list[dict]:
    ordered = [keep] + sorted(others, key=lambda m: (m["path"], m["id"]))
    dist_map = dist_map or {}
    out: list[dict] = []
    for m in ordered:
        is_keep = m["path"] == keep["path"]
        out.append(
            {
                "id": m["id"],
                "path": m["path"],
                "drive_label": m["drive_label"],
                "size_bytes": m["size_bytes"],
                "mtime": m["mtime"],
                "ext": m["ext"],
                "exif_datetime": m["exif_datetime"],
                "exif_camera": m["exif_camera"],
                "exif_gps": m["exif_gps"],
                "media_duration": m["media_duration"],
                "phash": m.get("phash"),
                "has_exif": m["has_exif"],
                "is_keep": is_keep,
                "is_exact_remove": m["path"] in exact_remove_paths,
                "distance_to_keep": 0 if is_keep else dist_map.get(m["path"]),
                "cues": _member_cues(m, ordered),
            }
        )
    return out


def _file_lookup(conn, paths: set[str]) -> dict[str, dict]:
    """Fetch full member metadata for every path referenced by a group."""
    lookup: dict[str, dict] = {}
    path_list = list(paths)
    chunk_size = 500
    for i in range(0, len(path_list), chunk_size):
        chunk = path_list[i : i + chunk_size]
        placeholders = ",".join("?" * len(chunk))
        rows = conn.execute(
            "SELECT id, path, drive_label, size_bytes, mtime, ext, "
            "exif_datetime, exif_camera, exif_gps, media_duration, phash "
            f"FROM files WHERE path IN ({placeholders})",
            chunk,
        ).fetchall()
        for r in rows:
            has_exif = bool(r["exif_datetime"] or r["exif_camera"] or r["exif_gps"])
            lookup[r["path"]] = {
                "id": r["id"],
                "path": r["path"],
                "drive_label": r["drive_label"],
                "size_bytes": r["size_bytes"] or 0,
                "mtime": r["mtime"] if r["mtime"] is not None else 0.0,
                "ext": r["ext"],
                "exif_datetime": r["exif_datetime"],
                "exif_camera": r["exif_camera"],
                "exif_gps": r["exif_gps"],
                "media_duration": r["media_duration"],
                "phash": r["phash"],
                "has_exif": has_exif,
            }
    return lookup


def _phash_distance(a: dict, b: dict) -> int | None:
    pa, pb = a.get("phash"), b.get("phash")
    if not pa or not pb:
        return None
    try:
        return (int(pa, 16) ^ int(pb, 16)).bit_count()
    except ValueError:
        return None


def filter_removals_by_distance(
    members: list[dict],
    keep_path: str,
    max_distance: int | None,
) -> list[dict]:
    """Return non-keeper members whose pHash distance to *keep_path* is within *max_distance*.

    Used when swapping the keeper of a ``near`` group so chained photos farther
    than *max_distance* from the newly chosen keeper are never marked for removal.
    """
    keeper = next((m for m in members if m.get("path") == keep_path), None)
    others = [m for m in members if m.get("path") != keep_path]
    if keeper is None or max_distance is None:
        return others
    verified: list[dict] = []
    for m in others:
        d = _phash_distance(keeper, m)
        if d is not None and d > max_distance:
            continue
        verified.append(m)
    return verified


def build_report(
    conn,
    *,
    max_distance: int | None = None,
    near_matching_enabled: bool | None = None,
    strategy: str = "keep_original",
) -> list[dict]:
    """Combine exact + near duplicate groups into the sorted review report."""
    if strategy not in VALID_STRATEGIES:
        raise ValueError(f"unknown strategy: {strategy!r}")

    settings = db.get_settings(conn)
    if max_distance is None:
        max_distance = settings["similarity_distance"]
    if near_matching_enabled is None:
        near_matching_enabled = settings["near_matching_enabled"]

    exact_groups = hashphase.duplicate_groups(conn, exact=True)
    near_groups = (
        phashphase.find_near_duplicates(conn, max_distance=max_distance)
        if near_matching_enabled
        else []
    )

    all_paths: set[str] = set()
    for g in exact_groups + near_groups:
        all_paths.update(g["paths"])
    lookup = _file_lookup(conn, all_paths)

    def make_row(g: dict, paths: list[str]) -> dict | None:
        members = [lookup[p] for p in paths if p in lookup]
        if len(members) < 2:
            return None  # exact duplicates only, or a file vanished from `files` since grouping
        match_type = g["match_type"]
        keep = _pick_keep(members, strategy=strategy, match_type=match_type)
        others = [m for m in members if m["path"] != keep["path"]]

        dist_map: dict[str, int] = {}
        min_dist = g.get("min_distance")
        max_dist = g.get("max_distance")

        if match_type == "near":
            # Star-verify every candidate removal directly against the chosen keeper
            # so transitive links never pull unrelated photos into the removal list.
            verified_others: list[dict] = []
            dists: list[int] = []
            for m in others:
                d = _phash_distance(keep, m)
                if d is not None:
                    if d > max_distance:
                        continue
                    dist_map[m["path"]] = d
                    dists.append(d)
                verified_others.append(m)
            if not verified_others:
                return None
            others = verified_others
            members = [keep] + others
            if dists:
                min_dist = min(dists)
                max_dist = max(dists)

        remove_paths = [m["path"] for m in others]
        final_paths = [m["path"] for m in members]
        exact_remove = list(remove_paths) if match_type == "exact" else []
        drives = {m["drive_label"] for m in members}
        return {
            "group_key": compute_group_key(final_paths),
            "match_type": match_type,
            "strategy": strategy,
            "file_count": len(members),
            "size_bytes": max(m["size_bytes"] for m in members),
            "wasted_bytes": sum(m["size_bytes"] for m in others),
            "min_distance": min_dist,
            "max_distance": max_dist,
            "cross_drive": len(drives) > 1,
            "recommended_keep": keep["path"],
            "recommended_remove": remove_paths,
            "all_paths": final_paths,
            "exact_remove_paths": exact_remove,
            "keeper_reasons": _keeper_reasons(
                keep, others, strategy=strategy, match_type=match_type
            ),
            "members": _serialize_members(
                keep,
                others,
                exact_remove_paths=set(exact_remove),
                dist_map=dist_map,
            ),
            "_dist_map": dist_map,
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
        absorbed_any = False
        dist_map: dict[str, int] = row["_dist_map"]
        # Absorb ANY exact row whose keeper appears in this near group (whether
        # as recommended_keep OR recommended_remove) so every file appears in
        # strictly one report row and keeper swaps never contradict another row.
        for p in [row["recommended_keep"], *list(row["recommended_remove"])]:
            absorbed = exact_rows.pop(p, None)
            if absorbed:
                absorbed_any = True
                p_dist = 0 if p == row["recommended_keep"] else dist_map.get(p)
                for extra_p in absorbed["recommended_remove"]:
                    if p_dist is not None:
                        dist_map[extra_p] = p_dist
                row["recommended_remove"] += absorbed["recommended_remove"]
                row["all_paths"] += absorbed["recommended_remove"]
                row["exact_remove_paths"] += absorbed["recommended_remove"]
                row["wasted_bytes"] += absorbed["wasted_bytes"]
                row["file_count"] += len(absorbed["recommended_remove"])
                row["cross_drive"] = row["cross_drive"] or absorbed["cross_drive"]
        if absorbed_any:
            keep = lookup[row["recommended_keep"]]
            others = [lookup[p] for p in row["recommended_remove"] if p in lookup]
            row["group_key"] = compute_group_key(row["all_paths"])
            row["size_bytes"] = max(m["size_bytes"] for m in [keep] + others)
            row["keeper_reasons"] = _keeper_reasons(
                keep, others, strategy=strategy, match_type="near"
            )
            row["members"] = _serialize_members(
                keep,
                others,
                exact_remove_paths=set(row["exact_remove_paths"]),
                dist_map=dist_map,
            )
        near_rows.append(row)

    rows = list(exact_rows.values()) + near_rows
    for r in rows:
        r.pop("_dist_map", None)
    rows.sort(key=lambda r: r["wasted_bytes"], reverse=True)
    return rows


def save_to_db(conn, rows: list[dict]) -> None:
    """Persist the report into the ``report`` table inside a single transaction."""
    with conn:
        conn.execute("DELETE FROM report")
        conn.executemany(
            "INSERT INTO report (group_id, group_key, match_type, file_count, size_bytes, "
            "wasted_bytes, min_distance, max_distance, cross_drive, recommended_keep, "
            "recommended_remove, all_paths, keeper_reasons_json, members_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    i,
                    r.get("group_key") or compute_group_key(r["all_paths"]),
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
                    json.dumps(r.get("keeper_reasons", [])),
                    json.dumps(r.get("members", [])),
                )
                for i, r in enumerate(rows, 1)
            ],
        )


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
