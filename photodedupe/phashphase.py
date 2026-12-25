"""Phase 4 — near-duplicate detection via perceptual hash.

Two stages, per the spec:

1. Compute ``phash`` (pHash, via ``imagehash``) for every image not yet
   hashed. Same thread-pool/batched-commit/resumable shape as hashphase.
2. Group images into near-duplicate clusters *without* an O(n^2) compare.
   We bucket two ways — a 24h capture-time sliding window and a +/-20%
   size sliding window — and only run the (cheap) Hamming-distance check
   within a bucket. A pair is memoized after its first evaluation so the
   two bucket passes never score the same pair twice. Buckets are capped at
   ``MAX_BUCKET_NEIGHBORS`` so a pathological cluster (hundreds of
   same-day/same-size screenshots) can't blow up runtime.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import islice

import imagehash
from PIL import Image
from tqdm import tqdm

from . import imaging  # noqa: F401 -- HEIF-registration side effect
from .constants import IMAGE_EXTENSIONS, STATUS_PHASH_DONE

log = logging.getLogger("photodedupe.phash")

BATCH_SIZE = 1000
CHUNK = 2000
DEFAULT_WORKERS = 16  # I/O-latency-bound reading full images, same reasoning as hashphase

TIME_WINDOW_SECONDS = 24 * 3600
SIZE_RATIO = 0.20
MAX_DISTANCE = 10  # spec: >10 is "probably different", never flagged
FLAG_DISTANCE = 5  # spec: 1-5 = near-identical, worth flagging; 0 = visually identical
MAX_BUCKET_NEIGHBORS = 300


@dataclass
class PhashStats:
    hashed: int = 0
    errors: int = 0


# --- stage 1: compute pHash ----------------------------------------------------


def compute_phash(path: str) -> str:
    with Image.open(path) as img:
        return str(imagehash.phash(img))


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


def run(conn, *, workers: int = DEFAULT_WORKERS, show_progress: bool = True) -> PhashStats:
    stats = PhashStats()
    placeholders = ",".join("?" * len(IMAGE_EXTENSIONS))
    rows = conn.execute(
        f"SELECT id, path FROM files WHERE phash IS NULL AND ext IN ({placeholders})",
        tuple(IMAGE_EXTENSIONS),
    ).fetchall()

    if not rows:
        log.info("phash: nothing to do (all images already hashed)")
        return stats

    log.info("phash: %d images", len(rows))
    batch: list[tuple[str, str, int]] = []
    bar = tqdm(total=len(rows), desc="phash", unit="file", disable=not show_progress)
    for id_, digest in _parallel([(r["id"], r["path"]) for r in rows], workers):
        bar.update(1)
        if digest is None:
            stats.errors += 1
            continue
        batch.append((digest, STATUS_PHASH_DONE, id_))
        stats.hashed += 1
        if len(batch) >= BATCH_SIZE:
            conn.executemany("UPDATE files SET phash=?, status=? WHERE id=?", batch)
            conn.commit()
            batch.clear()
    if batch:
        conn.executemany("UPDATE files SET phash=?, status=? WHERE id=?", batch)
        conn.commit()
    bar.close()
    return stats


# --- stage 2: bucketed near-duplicate grouping ---------------------------------


def _parse_capture_time(exif_datetime: str | None, mtime: float) -> float:
    """Best-effort capture timestamp: EXIF/ffprobe string, else file mtime."""
    if exif_datetime:
        cleaned = exif_datetime.split(".")[0].rstrip("Z")
        for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
            try:
                return time.mktime(time.strptime(cleaned, fmt))
            except ValueError:
                continue
    return mtime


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


def find_near_duplicates(conn) -> list[dict]:
    """Return near-duplicate groups, largest first, sorted by member count.

    Each image is only ever compared to others within a 24h capture-time
    window OR a +/-20% file-size window (spec Phase 4 bucketing), so this
    stays near-linear instead of O(n^2) over the whole image set.
    """
    rows = conn.execute(
        "SELECT id, path, drive_label, size_bytes, phash, exif_datetime, mtime "
        "FROM files WHERE phash IS NOT NULL"
    ).fetchall()

    items = [
        {
            "id": r["id"],
            "path": r["path"],
            "drive_label": r["drive_label"],
            "size_bytes": r["size_bytes"],
            "phash": r["phash"],
            "ts": _parse_capture_time(r["exif_datetime"], r["mtime"]),
        }
        for r in rows
    ]

    pair_distance: dict[tuple[int, int], int] = {}

    def distance(a: dict, b: dict) -> int:
        key = (a["id"], b["id"]) if a["id"] < b["id"] else (b["id"], a["id"])
        if key in pair_distance:
            return pair_distance[key]
        # imagehash's __sub__ returns numpy.int64, which sqlite3 silently
        # stores as a BLOB (buffer protocol) instead of INTEGER -- cast to a
        # plain int here so every downstream consumer (report table, CSV)
        # gets a real integer.
        d = int(imagehash.hex_to_hash(a["phash"]) - imagehash.hex_to_hash(b["phash"]))
        pair_distance[key] = d
        return d

    edges: list[tuple[int, int, int]] = []

    by_time = sorted(items, key=lambda it: it["ts"])
    for i, a in enumerate(by_time):
        for j in range(i + 1, min(i + 1 + MAX_BUCKET_NEIGHBORS, len(by_time))):
            b = by_time[j]
            if b["ts"] - a["ts"] > TIME_WINDOW_SECONDS:
                break
            d = distance(a, b)
            if d <= MAX_DISTANCE:
                edges.append((a["id"], b["id"], d))

    by_size = sorted(items, key=lambda it: it["size_bytes"])
    for i, a in enumerate(by_size):
        if a["size_bytes"] <= 0:
            continue
        for j in range(i + 1, min(i + 1 + MAX_BUCKET_NEIGHBORS, len(by_size))):
            b = by_size[j]
            if (b["size_bytes"] - a["size_bytes"]) / a["size_bytes"] > SIZE_RATIO:
                break
            key = (a["id"], b["id"]) if a["id"] < b["id"] else (b["id"], a["id"])
            if key in pair_distance:
                continue  # already scored in the time-window pass
            d = distance(a, b)
            if d <= MAX_DISTANCE:
                edges.append((a["id"], b["id"], d))

    uf = _UnionFind()
    for a_id, b_id, _ in edges:
        uf.union(a_id, b_id)

    by_id = {it["id"]: it for it in items}
    clusters: dict[int, dict] = {}
    for a_id, b_id, d in edges:
        root = uf.find(a_id)
        c = clusters.setdefault(root, {"ids": set(), "distances": []})
        c["ids"].update((a_id, b_id))
        c["distances"].append(d)

    groups = []
    for c in clusters.values():
        members = [by_id[i] for i in c["ids"]]
        drives = sorted({m["drive_label"] for m in members})
        size_bytes = max(m["size_bytes"] for m in members)
        groups.append(
            {
                "match_type": "near",
                "count": len(members),
                "min_distance": min(c["distances"]),
                "max_distance": max(c["distances"]),
                "cross_drive": len(drives) > 1,
                "drives": drives,
                "paths": [m["path"] for m in members],
                "size_bytes": size_bytes,
                "wasted_bytes": (len(members) - 1) * size_bytes,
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
