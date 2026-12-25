"""Phase 1 — Inventory: the fast, cheap, read-only pass.

Walks each drive root, records one row per photo/video file (path, size, mtime,
ext) into the ``files`` table, and nothing more. Deliberately *stat-only*:

  * It never opens file contents. ``quick_hash``/``full_hash`` (which require
    reading bytes) belong to the hashing phase, so that this pass stays "fast
    and cheap" even for 50k files on a slow USB drive.
  * It is idempotent. Reruns skip unchanged files; a file whose size or mtime
    changed since last time is re-flagged (status reset to 'scanned' and its
    derived columns cleared) so later phases reprocess it. This is done in a
    single SQL UPSERT so a rerun is one cheap batched write, not a read+diff.

Everything here is read-only against the filesystem, per the spec's safety
rules — inventory never moves or deletes anything.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from tqdm import tqdm

from .constants import MEDIA_EXTENSIONS

log = logging.getLogger("photodedupe.inventory")

# Rows buffered before an executemany/commit. Per-row commits are a major
# bottleneck at this scale (spec); batching keeps the writer busy.
BATCH_SIZE = 1000

# The condition "this file changed on disk since we last saw it". IS NOT is
# null-safe (NULL != NULL would be unknown, not true). ``files.*`` is the
# stored value; ``excluded.*`` is the value we're trying to insert.
_CHANGED = "(files.size_bytes IS NOT excluded.size_bytes OR files.mtime IS NOT excluded.mtime)"

# One statement handles both new files (INSERT) and previously-seen files
# (UPDATE). On an UPDATE we always refresh size/mtime/label/ext, but we only
# blow away derived work (hashes, EXIF, phash) and reset status when the file
# actually changed — otherwise resumed scans would throw away completed work.
UPSERT_SQL = f"""
INSERT INTO files (drive_label, path, size_bytes, mtime, ext, status)
VALUES (:drive_label, :path, :size_bytes, :mtime, :ext, 'scanned')
ON CONFLICT(path) DO UPDATE SET
    drive_label    = excluded.drive_label,
    ext            = excluded.ext,
    size_bytes     = excluded.size_bytes,
    mtime          = excluded.mtime,
    quick_hash     = CASE WHEN {_CHANGED} THEN NULL ELSE files.quick_hash END,
    full_hash      = CASE WHEN {_CHANGED} THEN NULL ELSE files.full_hash END,
    exif_datetime  = CASE WHEN {_CHANGED} THEN NULL ELSE files.exif_datetime END,
    exif_camera    = CASE WHEN {_CHANGED} THEN NULL ELSE files.exif_camera END,
    exif_gps       = CASE WHEN {_CHANGED} THEN NULL ELSE files.exif_gps END,
    media_duration = CASE WHEN {_CHANGED} THEN NULL ELSE files.media_duration END,
    phash          = CASE WHEN {_CHANGED} THEN NULL ELSE files.phash END,
    status         = CASE WHEN {_CHANGED} THEN 'scanned' ELSE files.status END
"""


@dataclass
class InventoryStats:
    """Per-run counters, reported at the end of a scan."""

    seen: int = 0  # media files found on disk and upserted
    dir_errors: int = 0  # directories we couldn't read
    file_errors: int = 0  # files we couldn't stat
    per_drive: dict[str, int] = field(default_factory=dict)

    def bump_drive(self, label: str) -> None:
        self.per_drive[label] = self.per_drive.get(label, 0) + 1


def iter_media_files(
    root: str | Path, stats: InventoryStats | None = None
) -> Iterator[tuple[str, int, float, str]]:
    """Yield ``(path, size_bytes, mtime, ext)`` for media files under *root*.

    Uses an explicit ``os.scandir`` stack (cheaper than ``os.walk`` on huge
    trees, and lets us swallow per-entry errors). Symlinks are skipped to avoid
    loops and double-counting. Errors are logged and skipped — a single
    unreadable dir or file must never abort a multi-hour scan. If *stats* is
    given, directory/file errors are tallied on it.
    """
    stack: list[str] = [os.fspath(root)]
    while stack:
        current = stack.pop()
        try:
            scan_it = os.scandir(current)
        except OSError as exc:
            log.warning("cannot open directory %s: %s", current, exc)
            if stats is not None:
                stats.dir_errors += 1
            continue
        with scan_it:
            for entry in scan_it:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        ext = os.path.splitext(entry.name)[1].lower()
                        if ext in MEDIA_EXTENSIONS:
                            st = entry.stat(follow_symlinks=False)
                            yield entry.path, st.st_size, st.st_mtime, ext
                except OSError as exc:
                    log.warning("cannot stat entry %s: %s", entry.path, exc)
                    if stats is not None:
                        stats.file_errors += 1


def run(
    conn,
    drives: Iterable[tuple[str, str | Path]],
    *,
    batch_size: int = BATCH_SIZE,
    show_progress: bool = True,
) -> InventoryStats:
    """Inventory every drive in *drives* into the ``files`` table.

    *drives* is an iterable of ``(label, root_path)``. Returns an
    :class:`InventoryStats`. The database connection is committed in batches
    and once more at the end.
    """
    stats = InventoryStats()
    batch: list[dict] = []

    def flush() -> None:
        if not batch:
            return
        conn.executemany(UPSERT_SQL, batch)
        conn.commit()
        batch.clear()

    for label, root in drives:
        root = Path(root)
        if not root.exists():
            log.warning("drive root does not exist, skipping: %s (%s)", root, label)
            continue
        log.info("scanning drive %r at %s", label, root)
        bar = tqdm(
            desc=f"scan {label}",
            unit="file",
            disable=not show_progress,
            leave=True,
        )
        for path, size, mtime, ext in iter_media_files(root, stats):
            batch.append(
                {
                    "drive_label": label,
                    "path": path,
                    "size_bytes": size,
                    "mtime": mtime,
                    "ext": ext,
                }
            )
            stats.seen += 1
            stats.bump_drive(label)
            bar.update(1)
            if len(batch) >= batch_size:
                flush()
        bar.close()

    flush()
    log.info(
        "inventory complete: %d files seen across %d drive(s)",
        stats.seen,
        len(stats.per_drive),
    )
    return stats
