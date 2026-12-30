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
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import islice

from tqdm import tqdm

from .constants import IMAGE_EXTENSIONS, STATUS_EXIF_DONE, STATUS_HASHED, STATUS_SCANNED
from .exif_extract import extract_image_metadata, extract_video_metadata, ffprobe_path

log = logging.getLogger("photodedupe.metadata")

BATCH_SIZE = 1000
CHUNK = 64
DEFAULT_WORKERS = 16

_IMAGE_UPDATE_SQL = (
    "UPDATE files SET exif_datetime=?, exif_camera=?, exif_gps=?, exif_checked=1, "
    f"status = CASE WHEN status IN ('{STATUS_SCANNED}', '{STATUS_HASHED}') "
    f"THEN '{STATUS_EXIF_DONE}' ELSE status END "
    "WHERE id=?"
)
_VIDEO_UPDATE_SQL = (
    "UPDATE files SET exif_datetime=?, media_duration=?, exif_checked=1, "
    f"status = CASE WHEN status IN ('{STATUS_SCANNED}', '{STATUS_HASHED}') "
    f"THEN '{STATUS_EXIF_DONE}' ELSE status END "
    "WHERE id=?"
)


@dataclass
class MetadataStats:
    images_processed: int = 0
    videos_processed: int = 0
    unreadable: int = 0
    ffprobe_missing: bool = False
    videos_pending: int = 0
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
    sql = f"SELECT id, path FROM files WHERE exif_checked = 0 AND ext {op} ({placeholders})"
    return conn.execute(sql, tuple(IMAGE_EXTENSIONS)).fetchall()


def _run_image_pass(
    conn,
    rows: list,
    workers: int,
    show_progress: bool,
    *,
    on_progress: Callable[[dict], None] | None = None,
    cancel_event: threading.Event | None = None,
    pause_event: threading.Event | None = None,
) -> tuple[int, int, bool]:
    def fn(row: tuple[int, str]) -> tuple[int, dict]:
        id_, path = row
        return id_, extract_image_metadata(path)

    written = 0
    unreadable = 0
    processed = 0
    cancelled = False
    total = len(rows)
    batch: list[tuple] = []
    bar = tqdm(total=total, desc="metadata (images)", unit="file", disable=not show_progress)

    def flush() -> None:
        if not batch:
            return
        conn.executemany(_IMAGE_UPDATE_SQL, batch)
        conn.commit()
        batch.clear()

    pairs = [(r["id"], r["path"]) for r in rows]
    with ThreadPoolExecutor(max_workers=workers) as ex:
        it = iter(pairs)
        while True:
            if _wait_if_paused(pause_event, cancel_event, flush):
                cancelled = True
                break
            chunk = list(islice(it, CHUNK))
            if not chunk:
                break
            for id_, meta in ex.map(fn, chunk):
                bar.update(1)
                processed += 1
                if meta.get("_unreadable"):
                    unreadable += 1
                    continue
                batch.append((meta["exif_datetime"], meta["exif_camera"], meta["exif_gps"], id_))
                written += 1
                if len(batch) >= BATCH_SIZE:
                    flush()
            if on_progress is not None:
                on_progress(
                    {
                        "phase": "metadata-images",
                        "done": processed,
                        "total": total,
                        "errors": unreadable,
                    }
                )
    flush()
    bar.close()
    return written, unreadable, cancelled


def _run_video_pass(
    conn,
    rows: list,
    ffprobe: str,
    workers: int,
    show_progress: bool,
    *,
    on_progress: Callable[[dict], None] | None = None,
    cancel_event: threading.Event | None = None,
    pause_event: threading.Event | None = None,
) -> tuple[int, int, bool]:
    def fn(row: tuple[int, str]) -> tuple[int, dict]:
        id_, path = row
        return id_, extract_video_metadata(path, ffprobe=ffprobe)

    written = 0
    unreadable = 0
    processed = 0
    cancelled = False
    total = len(rows)
    batch: list[tuple] = []
    bar = tqdm(total=total, desc="metadata (video)", unit="file", disable=not show_progress)

    def flush() -> None:
        if not batch:
            return
        conn.executemany(_VIDEO_UPDATE_SQL, batch)
        conn.commit()
        batch.clear()

    pairs = [(r["id"], r["path"]) for r in rows]
    with ThreadPoolExecutor(max_workers=workers) as ex:
        it = iter(pairs)
        while True:
            if _wait_if_paused(pause_event, cancel_event, flush):
                cancelled = True
                break
            chunk = list(islice(it, CHUNK))
            if not chunk:
                break
            for id_, meta in ex.map(fn, chunk):
                bar.update(1)
                processed += 1
                if meta.get("_unreadable"):
                    unreadable += 1
                    continue
                batch.append((meta["exif_datetime"], meta["media_duration"], id_))
                written += 1
                if len(batch) >= BATCH_SIZE:
                    flush()
            if on_progress is not None:
                on_progress(
                    {
                        "phase": "metadata-video",
                        "done": processed,
                        "total": total,
                        "errors": unreadable,
                    }
                )
    flush()
    bar.close()
    return written, unreadable, cancelled


def run(
    conn,
    *,
    workers: int = DEFAULT_WORKERS,
    show_progress: bool = True,
    on_progress: Callable[[dict], None] | None = None,
    cancel_event: threading.Event | None = None,
    pause_event: threading.Event | None = None,
) -> MetadataStats:
    stats = MetadataStats()

    img_rows = _pending_rows(conn, images=True)
    if img_rows:
        log.info("metadata: %d image files", len(img_rows))
        done, unreadable, cancelled = _run_image_pass(
            conn,
            img_rows,
            workers,
            show_progress,
            on_progress=on_progress,
            cancel_event=cancel_event,
            pause_event=pause_event,
        )
        stats.images_processed = done
        stats.unreadable += unreadable
        if cancelled:
            stats.cancelled = True
            return stats
    else:
        log.info("metadata: no images pending")

    if _wait_if_paused(pause_event, cancel_event):
        stats.cancelled = True
        return stats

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
        done, unreadable, cancelled = _run_video_pass(
            conn,
            vid_rows,
            ffprobe,
            workers,
            show_progress,
            on_progress=on_progress,
            cancel_event=cancel_event,
            pause_event=pause_event,
        )
        stats.videos_processed = done
        stats.unreadable += unreadable
        if cancelled:
            stats.cancelled = True
            return stats
    else:
        log.info("metadata: no videos pending")

    return stats
