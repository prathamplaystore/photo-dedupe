"""Phase 4 — near-duplicate detection via perceptual hash.

Two stages:

1. Compute EXIF-transposed ``phash`` (via ``imagehash`` + ``ImageOps.exif_transpose``)
   for every image not yet hashed, using a chunked thread pool and batched commits.
2. Group images into near-duplicate clusters using deduplicated 4×16-bit
   Multi-Index Hashing (MIH) over 64-bit hashes, followed by star verification
   so transitive chaining can never merge unrelated photos beyond ``max_distance``.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import islice

import imagehash
from PIL import Image, ImageOps
from tqdm import tqdm

from . import db, imaging  # noqa: F401 -- HEIF-registration side effect
from .constants import IMAGE_EXTENSIONS, STATUS_PHASH_DONE

log = logging.getLogger("photodedupe.phash")

BATCH_SIZE = 1000
CHUNK = 64
DEFAULT_WORKERS = 16  # I/O-latency-bound reading full images, same reasoning as hashphase

DEFAULT_MAX_DISTANCE = 7
MAX_DISTANCE = 7  # balanced default; configurable via app_settings / max_distance arg
FLAG_DISTANCE = 5  # 1-5 = near-identical; 0 = visually identical

# Precomputed 16-bit XOR masks for 4x16-bit MIH band lookups:
#   d <= 3  -> exact band match (1 mask/band)
#   d <= 7  -> exact + 1-bit flip (17 masks/band)
#   d <= 11 -> exact + 1-bit + 2-bit flips (137 masks/band)
_MASKS_0: tuple[int, ...] = (0,)
_MASKS_1: tuple[int, ...] = (0,) + tuple(1 << i for i in range(16))
_MASKS_2: tuple[int, ...] = _MASKS_1 + tuple(
    (1 << i) | (1 << j) for i in range(16) for j in range(i + 1, 16)
)


@dataclass
class PhashStats:
    hashed: int = 0
    errors: int = 0
    cancelled: bool = False


def _wait_if_paused(
    pause_event: threading.Event | None,
    cancel_event: threading.Event | None,
    on_before_wait: Callable[[], None] | None = None,
) -> bool:
    if pause_event is not None and pause_event.is_set():
        if on_before_wait is not None:
            on_before_wait()
        while pause_event.is_set():
            if cancel_event is not None and cancel_event.is_set():
                return True
            time.sleep(0.05)
    return bool(cancel_event is not None and cancel_event.is_set())


# --- stage 1: compute pHash ----------------------------------------------------


def compute_phash(path: str) -> str:
    with Image.open(path) as img:
        transposed = ImageOps.exif_transpose(img)
        return str(imagehash.phash(transposed))


def _safe(row: tuple[int, str]) -> tuple[int, str | None]:
    id_, path = row
    try:
        return id_, compute_phash(path)
    except Exception as exc:
        # Broad catch deliberate: corrupt/truncated images raise many Pillow
        # exception types, none of which should abort a multi-hour pass.
        log.warning("cannot phash %s: %s", path, exc)
        return id_, None


def _parallel(rows: Iterable[tuple[int, str]], workers: int) -> Iterator[tuple[int, str | None]]:
    with ThreadPoolExecutor(max_workers=workers) as ex:
        it = iter(rows)
        while True:
            chunk = list(islice(it, CHUNK))
            if not chunk:
                break
            yield from ex.map(_safe, chunk)


def run(
    conn,
    *,
    workers: int = DEFAULT_WORKERS,
    show_progress: bool = True,
    on_progress: Callable[[dict], None] | None = None,
    cancel_event: threading.Event | None = None,
    pause_event: threading.Event | None = None,
) -> PhashStats:
    stats = PhashStats()
    placeholders = ",".join("?" * len(IMAGE_EXTENSIONS))
    rows = conn.execute(
        f"SELECT id, path FROM files WHERE phash IS NULL AND ext IN ({placeholders})",
        tuple(IMAGE_EXTENSIONS),
    ).fetchall()

    if not rows:
        log.info("phash: nothing to do (all images already hashed)")
        return stats

    total = len(rows)
    processed = 0
    log.info("phash: %d images", total)
    batch: list[tuple[str, str, int]] = []
    bar = tqdm(total=total, desc="phash", unit="file", disable=not show_progress)

    def flush() -> None:
        if not batch:
            return
        conn.executemany("UPDATE files SET phash=?, status=? WHERE id=?", batch)
        conn.commit()
        batch.clear()

    pairs = [(r["id"], r["path"]) for r in rows]
    with ThreadPoolExecutor(max_workers=workers) as ex:
        it = iter(pairs)
        while True:
            if _wait_if_paused(pause_event, cancel_event, flush):
                stats.cancelled = True
                break
            chunk = list(islice(it, CHUNK))
            if not chunk:
                break
            for id_, digest in ex.map(_safe, chunk):
                bar.update(1)
                processed += 1
                if digest is None:
                    stats.errors += 1
                    continue
                batch.append((digest, STATUS_PHASH_DONE, id_))
                stats.hashed += 1
                if len(batch) >= BATCH_SIZE:
                    flush()
            if on_progress is not None:
                on_progress(
                    {
                        "phase": "phash",
                        "done": processed,
                        "total": total,
                        "errors": stats.errors,
                    }
                )
    flush()
    bar.close()
    return stats


# --- stage 2: deduplicated 4x16-bit MIH + star verification --------------------


class _UnionFind:
    def __init__(self):
        self.parent: dict[int, int] = {}

    def find(self, x: int) -> int:
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb


def _anchor_key(item: dict) -> tuple:
    """Deterministic anchor priority for star-splitting chained components."""
    return (
        0 if item["has_exif"] else 1,
        -item["size_bytes"],
        item["mtime"],
        item["path"],
    )


def _split_into_stars(members: list[dict], max_distance: int) -> list[tuple[dict, list[dict]]]:
    """Partition a connected component into star clusters around high-priority anchors.

    Every member in a returned ``(anchor, star_members)`` cluster is guaranteed
    to be within ``max_distance`` Hamming distance directly of ``anchor``.
    """
    remaining = sorted(members, key=_anchor_key)
    stars: list[tuple[dict, list[dict]]] = []
    while len(remaining) >= 2:
        anchor = remaining[0]
        anchor_h = anchor["phash_int"]
        star: list[dict] = []
        leftover: list[dict] = []
        for m in remaining:
            if (m["phash_int"] ^ anchor_h).bit_count() <= max_distance:
                star.append(m)
            else:
                leftover.append(m)
        if len(star) >= 2:
            stars.append((anchor, star))
        remaining = leftover
    return stars


def _mih_edges(unique_hashes: list[int], max_distance: int) -> list[tuple[int, int]]:
    """Find all pairs ``(u, v)`` with ``u < v`` and Hamming distance <= *max_distance*."""
    n = len(unique_hashes)
    if n < 2 or max_distance <= 0:
        return []

    if max_distance > 11:
        edges: list[tuple[int, int]] = []
        for u in range(n):
            hu = unique_hashes[u]
            for v in range(u + 1, n):
                if (hu ^ unique_hashes[v]).bit_count() <= max_distance:
                    edges.append((u, v))
        return edges

    if max_distance <= 3:
        masks = _MASKS_0
    elif max_distance <= 7:
        masks = _MASKS_1
    else:
        masks = _MASKS_2

    tables: list[dict[int, list[int]]] = [{}, {}, {}, {}]
    for idx, h in enumerate(unique_hashes):
        tables[0].setdefault(h & 0xFFFF, []).append(idx)
        tables[1].setdefault((h >> 16) & 0xFFFF, []).append(idx)
        tables[2].setdefault((h >> 32) & 0xFFFF, []).append(idx)
        tables[3].setdefault((h >> 48) & 0xFFFF, []).append(idx)

    edges = []
    for u, hu in enumerate(unique_hashes):
        seen: set[int] = set()
        bands = (
            hu & 0xFFFF,
            (hu >> 16) & 0xFFFF,
            (hu >> 32) & 0xFFFF,
            (hu >> 48) & 0xFFFF,
        )
        for b in range(4):
            table = tables[b]
            bval = bands[b]
            for mask in masks:
                bucket = table.get(bval ^ mask)
                if not bucket:
                    continue
                for v in bucket:
                    if v <= u or v in seen:
                        continue
                    if (hu ^ unique_hashes[v]).bit_count() <= max_distance:
                        seen.add(v)
                        edges.append((u, v))
    return edges


def find_near_duplicates(conn, *, max_distance: int | None = None) -> list[dict]:
    """Return near-duplicate groups, largest first, sorted by member count.

    Uses deduplicated 4×16-bit Multi-Index Hashing (MIH) over 64-bit perceptual
    hashes so matching works across arbitrary file-size or date differences
    (such as a 4 MB original vs. a 180 KB WhatsApp copy saved months later),
    followed by star verification so transitive chains cannot merge unrelated
    photos beyond *max_distance*.
    """
    if max_distance is None:
        max_distance = db.get_settings(conn)["similarity_distance"]

    rows = conn.execute(
        "SELECT id, path, drive_label, size_bytes, phash, exif_datetime, exif_camera, "
        "exif_gps, mtime FROM files WHERE phash IS NOT NULL"
    ).fetchall()

    by_hash: dict[int, list[dict]] = {}
    for r in rows:
        try:
            phash_int = int(r["phash"], 16)
        except (TypeError, ValueError):
            log.warning("ignoring invalid phash %r for %s", r["phash"], r["path"])
            continue
        item = {
            "id": r["id"],
            "path": r["path"],
            "drive_label": r["drive_label"],
            "size_bytes": r["size_bytes"] or 0,
            "phash": r["phash"],
            "phash_int": phash_int,
            "mtime": r["mtime"] if r["mtime"] is not None else 0.0,
            "has_exif": bool(r["exif_datetime"] or r["exif_camera"] or r["exif_gps"]),
        }
        by_hash.setdefault(phash_int, []).append(item)

    unique_hashes = list(by_hash.keys())
    edges = _mih_edges(unique_hashes, max_distance)

    uf = _UnionFind()
    for u, v in edges:
        uf.union(u, v)

    components: dict[int, list[int]] = {}
    for u in range(len(unique_hashes)):
        if u in uf.parent:
            root = uf.find(u)
            components.setdefault(root, []).append(u)
        elif len(by_hash[unique_hashes[u]]) >= 2:
            components[u] = [u]

    groups: list[dict] = []
    for node_indices in components.values():
        members = [item for u in node_indices for item in by_hash[unique_hashes[u]]]
        if len(members) < 2:
            continue

        # Fast path when all members share one hash or two connected hashes:
        # every pair is already guaranteed <= max_distance.
        if len(node_indices) <= 2:
            anchor = min(members, key=_anchor_key)
            stars = [(anchor, members)]
        else:
            stars = _split_into_stars(members, max_distance)

        for anchor, star_members in stars:
            anchor_h = anchor["phash_int"]
            dists = [
                (m["phash_int"] ^ anchor_h).bit_count()
                for m in star_members
                if m["id"] != anchor["id"]
            ]
            drives = sorted({m["drive_label"] for m in star_members})
            size_bytes = max(m["size_bytes"] for m in star_members)
            groups.append(
                {
                    "match_type": "near",
                    "count": len(star_members),
                    "min_distance": min(dists) if dists else 0,
                    "max_distance": max(dists) if dists else 0,
                    "cross_drive": len(drives) > 1,
                    "drives": drives,
                    "paths": [m["path"] for m in star_members],
                    "size_bytes": size_bytes,
                    "wasted_bytes": (len(star_members) - 1) * size_bytes,
                }
            )

    groups.sort(key=lambda g: g["count"], reverse=True)
    return groups


def summarize(groups: list[dict]) -> dict:
    return {
        "groups": len(groups),
        "cross_drive_groups": sum(1 for g in groups if g["cross_drive"]),
        "flagged_groups": sum(1 for g in groups if g["min_distance"] <= FLAG_DISTANCE),
        "files_in_groups": sum(g["count"] for g in groups),
    }
