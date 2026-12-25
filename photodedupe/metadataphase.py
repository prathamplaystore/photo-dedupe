"""Phase 3 — metadata extraction, orchestration.

Same shape as ``hashphase``: a thread pool (I/O-latency-bound, not
CPU-bound — see hashphase's docstring for why threads over processes here),
batched commits, and resumability via ``status``. Images and video are two
separate passes since they use different extractors and touch different
columns.

Resumable: both passes select rows whose ``status`` hasn't reached
``exif_done``/``phash_done`` yet, so an interrupted run picks up wherever it
stopped rather than re-processing already-done files.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import islice

from tqdm import tqdm

from .constants import IMAGE_EXTENSIONS, STATUS_EXIF_DONE, STATUS_PHASH_DONE
from .exif_extract import extract_image_metadata, extract_video_metadata, ffprobe_path

log = logging.getLogger("photodedupe.metadata")

BATCH_SIZE = 1000
CHUNK = 2000
DEFAULT_WORKERS = 16

_DONE_STATUSES = (STATUS_EXIF_DONE, STATUS_PHASH_DONE)

_IMAGE_UPDATE_SQL = (
    "UPDATE files SET exif_datetime=?, exif_camera=?, exif_gps=?, status=? WHERE id=?"
)
_VIDEO_UPDATE_SQL = "UPDATE files SET exif_datetime=?, media_duration=?, status=? WHERE id=?"


@dataclass
class MetadataStats:
    images_processed: int = 0
    videos_processed: int = 0
    ffprobe_missing: bool = False
    videos_pending: int = 0


def _parallel(
    rows: Iterable[tuple[int, str]], fn: Callable, workers: int
) -> Iterator[tuple[int, dict]]:
    """Yield (id, metadata_dict), running *fn* over *rows* in a thread pool.

    Chunked submission bounds outstanding work to ``CHUNK`` items, same
    memory-flat reasoning as hashphase._parallel.
    """
    with ThreadPoolExecutor(max_workers=workers) as ex:
        it = iter(rows)
        while True:
            chunk = list(islice(it, CHUNK))
            if not chunk:
                break
            yield from ex.map(fn, chunk)


def _pending_rows(conn, *, images: bool) -> list:
    placeholders = ",".join("?" * len(IMAGE_EXTENSIONS))
    op = "IN" if images else "NOT IN"
    sql = f"SELECT id, path FROM files WHERE status NOT IN (?, ?) AND ext {op} ({placeholders})"
    return conn.execute(sql, (*_DONE_STATUSES, *IMAGE_EXTENSIONS)).fetchall()


def _run_image_pass(conn, rows: list, workers: int, show_progress: bool) -> int:
    def fn(row: tuple[int, str]) -> tuple[int, dict]:
        id_, path = row
        return id_, extract_image_metadata(path)

    written = 0
    batch: list[tuple] = []
    bar = tqdm(total=len(rows), desc="metadata (images)", unit="file", disable=not show_progress)
    for id_, meta in _parallel([(r["id"], r["path"]) for r in rows], fn, workers):
        bar.update(1)
        batch.append(
            (meta["exif_datetime"], meta["exif_camera"], meta["exif_gps"], STATUS_EXIF_DONE, id_)
        )
        written += 1
        if len(batch) >= BATCH_SIZE:
            conn.executemany(_IMAGE_UPDATE_SQL, batch)
            conn.commit()
            batch.clear()
    if batch:
        conn.executemany(_IMAGE_UPDATE_SQL, batch)
        conn.commit()
    bar.close()
    return written


def _run_video_pass(conn, rows: list, ffprobe: str, workers: int, show_progress: bool) -> int:
    def fn(row: tuple[int, str]) -> tuple[int, dict]:
        id_, path = row
        return id_, extract_video_metadata(path, ffprobe=ffprobe)

    written = 0
    batch: list[tuple] = []
    bar = tqdm(total=len(rows), desc="metadata (video)", unit="file", disable=not show_progress)
    for id_, meta in _parallel([(r["id"], r["path"]) for r in rows], fn, workers):
        bar.update(1)
        batch.append((meta["exif_datetime"], meta["media_duration"], STATUS_EXIF_DONE, id_))
        written += 1
        if len(batch) >= BATCH_SIZE:
            conn.executemany(_VIDEO_UPDATE_SQL, batch)
            conn.commit()
            batch.clear()
    if batch:
        conn.executemany(_VIDEO_UPDATE_SQL, batch)
        conn.commit()
    bar.close()
    return written


def run(conn, *, workers: int = DEFAULT_WORKERS, show_progress: bool = True) -> MetadataStats:
    stats = MetadataStats()

    img_rows = _pending_rows(conn, images=True)
    if img_rows:
        log.info("metadata: %d image files", len(img_rows))
        stats.images_processed = _run_image_pass(conn, img_rows, workers, show_progress)
    else:
        log.info("metadata: no images pending")

    vid_rows = _pending_rows(conn, images=False)
    ffprobe = ffprobe_path()
    if not ffprobe:
        stats.ffprobe_missing = True
        stats.videos_pending = len(vid_rows)
        if vid_rows:
            log.warning(
                "ffprobe not found on PATH — skipping metadata for %d video file(s); "
                "install ffmpeg and re-run to pick these up",
                len(vid_rows),
            )
    elif vid_rows:
        log.info("metadata: %d video files", len(vid_rows))
        stats.videos_processed = _run_video_pass(conn, vid_rows, ffprobe, workers, show_progress)
    else:
        log.info("metadata: no videos pending")

    return stats
