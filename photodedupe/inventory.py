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
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from tqdm import tqdm

from .constants import MEDIA_EXTENSIONS

log = logging.getLogger("photodedupe.inventory")

# Rows buffered before an executemany/commit. Per-row commits are a major
# bottleneck at this scale (spec); batching keeps the writer busy.
BATCH_SIZE = 1000

# System, NAS, and quarantine directories skipped during inventory (exact
# lowercase directory name match).
SKIP_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".spotlight-v100",
        ".trashes",
        ".fseventsd",
        "$recycle.bin",
        "system volume information",
        "@eadir",
        ".appledouble",
        "_duplicates_review",
    }
)

_IS_JUNCTION = getattr(os.path, "isjunction", lambda _path: False)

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
    exif_checked   = CASE WHEN {_CHANGED} THEN 0 ELSE files.exif_checked END,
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
    pruned: int = 0  # stale rows removed for files no longer on disk
    cancelled: bool = False
    per_drive: dict[str, int] = field(default_factory=dict)

    def bump_drive(self, label: str) -> None:
        self.per_drive[label] = self.per_drive.get(label, 0) + 1


def _wait_if_paused(
    pause_event: threading.Event | None,
    cancel_event: threading.Event | None,
    on_before_wait: Callable[[], None] | None = None,
) -> bool:
    """Wait while *pause_event* is set. Returns True if cancelled."""
    if pause_event is not None and pause_event.is_set():
        if on_before_wait is not None:
            on_before_wait()
        while pause_event.is_set():
            if cancel_event is not None and cancel_event.is_set():
                return True
            time.sleep(0.05)
    return bool(cancel_event is not None and cancel_event.is_set())


def _is_under_root(path: str, root: str) -> bool:
    p = os.path.normcase(os.path.abspath(path))
    r = os.path.normcase(os.path.abspath(root))
    if r.endswith(os.sep):
        return p.startswith(r)
    return p == r or p.startswith(r + os.sep)


def iter_media_files(
    root: str | Path,
    stats: InventoryStats | None = None,
    *,
    cancel_event: threading.Event | None = None,
    pause_event: threading.Event | None = None,
    on_dir: Callable[[str, int], None] | None = None,
) -> Iterator[tuple[str, int, float, str]]:
    """Yield ``(path, size_bytes, mtime, ext)`` for media files under *root*.

    Uses an explicit ``os.scandir`` stack (cheaper than ``os.walk`` on huge
    trees, and lets us swallow per-entry errors). Symlinks, Windows junctions,
    macOS AppleDouble ``._*`` files, and system/quarantine directories are
    skipped. Errors are logged and skipped — a single unreadable dir or file
    must never abort a multi-hour scan.
    """
    stack: list[str] = [os.path.abspath(os.fspath(root))]
    dirs_scanned = 0
    last_dir_tick = 0.0
    while stack:
        if _wait_if_paused(pause_event, cancel_event):
            return
        current = stack.pop()
        dirs_scanned += 1
        if on_dir is not None:
            now = time.monotonic()
            if dirs_scanned == 1 or (now - last_dir_tick) >= 1.5:
                last_dir_tick = now
                on_dir(current, dirs_scanned)
        try:
            scan_it = os.scandir(current)
        except OSError as exc:
            log.warning("cannot open directory %s: %s", current, exc)
            if stats is not None:
                stats.dir_errors += 1
            continue
        with scan_it:
            for entry in scan_it:
                if cancel_event is not None and cancel_event.is_set():
                    return
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name.lower() in SKIP_DIR_NAMES:
                            continue
                        if _IS_JUNCTION(entry.path):
                            continue
                        stack.append(os.path.abspath(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        if entry.name.startswith("._"):
                            continue
                        ext = os.path.splitext(entry.name)[1].lower()
                        if ext in MEDIA_EXTENSIONS:
                            abs_entry = os.path.abspath(entry.path)
                            # SQLite requires valid UTF-8 strings; skip and log NTFS surrogate names.
                            abs_entry.encode("utf-8")
                            st = entry.stat(follow_symlinks=False)
                            yield abs_entry, st.st_size, st.st_mtime, ext
                except (OSError, UnicodeEncodeError) as exc:
                    log.warning("cannot stat or encode entry %r: %s", entry.path, exc)
                    if stats is not None:
                        stats.file_errors += 1


def run(
    conn,
    drives: Iterable[tuple[str, str | Path]],
    *,
    batch_size: int = BATCH_SIZE,
    show_progress: bool = True,
    on_progress: Callable[[dict], None] | None = None,
    cancel_event: threading.Event | None = None,
    pause_event: threading.Event | None = None,
    replace_roots: bool = False,
) -> InventoryStats:
    """Inventory every drive in *drives* into the ``files`` table.

    *drives* is an iterable of ``(label, root_path)``. Returns an
    :class:`InventoryStats`. The database connection is committed in batches
    and once more at the end.
    """
    stats = InventoryStats()
    batch: list[dict] = []

    conn.execute("CREATE TEMP TABLE IF NOT EXISTS _inventory_seen (path TEXT PRIMARY KEY)")

    def flush() -> None:
        if not batch:
            return
        conn.executemany(UPSERT_SQL, batch)
        conn.executemany(
            "INSERT OR IGNORE INTO _inventory_seen (path) VALUES (?)",
            [(b["path"],) for b in batch],
        )
        conn.commit()
        batch.clear()

    drive_list = [(label, os.path.abspath(os.fspath(root))) for label, root in drives]
    active_labels = [label for label, _ in drive_list]
    active_roots = [root_str for _, root_str in drive_list]
    all_roots_exist = bool(drive_list) and all(Path(r).exists() for _, r in drive_list)

    if replace_roots and all_roots_exist:
        # Remove files & scan_roots from previously scanned folders that are no
        # longer part of this selection so old folders never leak into Review.
        stale_files = conn.execute("SELECT id, path FROM files").fetchall()
        drop_ids = [
            (r["id"],)
            for r in stale_files
            if not any(_is_under_root(r["path"], root_str) for root_str in active_roots)
        ]
        placeholders = ",".join("?" * len(active_labels))
        with conn:
            conn.execute(
                f"DELETE FROM scan_roots WHERE drive_label NOT IN ({placeholders})",
                active_labels,
            )
            if drop_ids:
                conn.executemany("DELETE FROM files WHERE id = ?", drop_ids)
                conn.execute("DELETE FROM report")
                stats.pruned += len(drop_ids)

    for label, root_str in drive_list:
        if _wait_if_paused(pause_event, cancel_event, flush):
            stats.cancelled = True
            break

        root_path = Path(root_str)
        if not root_path.exists():
            log.warning("drive root does not exist, skipping: %s (%s)", root_path, label)
            continue

        conn.execute(
            "INSERT INTO scan_roots (drive_label, root_path, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(drive_label) DO UPDATE SET "
            "root_path = excluded.root_path, updated_at = excluded.updated_at",
            (label, root_str, time.time()),
        )
        conn.execute("DELETE FROM _inventory_seen")
        conn.commit()

        dir_errors_before = stats.dir_errors
        log.info("scanning drive %r at %s", label, root_str)
        bar = tqdm(
            desc=f"scan {label}",
            unit="file",
            disable=not show_progress,
            leave=True,
        )
        progress_state = {
            "dirs": 0,
            "current_dir": root_str,
            "last_emit": 0.0,
            "last_flush": time.monotonic(),
        }

        def _emit_scan_progress(
            force: bool = False,
            _state: dict = progress_state,
            _label: str = label,
        ) -> None:
            if on_progress is None:
                return
            now = time.monotonic()
            if not force and (now - _state["last_emit"]) < 1.5:
                return
            _state["last_emit"] = now
            on_progress(
                {
                    "phase": "scan",
                    "done": stats.seen,
                    "total": None,
                    "drive_label": _label,
                    "dirs_scanned": _state["dirs"],
                    "current_dir": _state["current_dir"],
                    "errors": stats.dir_errors + stats.file_errors,
                }
            )

        def _on_dir(
            dir_path: str,
            dir_count: int,
            _state: dict = progress_state,
            _emit: Callable[..., None] = _emit_scan_progress,
        ) -> None:
            _state["dirs"] = dir_count
            _state["current_dir"] = dir_path
            _emit(force=True)

        for path, size, mtime, ext in iter_media_files(
            root_str,
            stats,
            cancel_event=cancel_event,
            pause_event=pause_event,
            on_dir=_on_dir,
        ):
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
            now_mono = time.monotonic()
            if len(batch) >= batch_size or (now_mono - progress_state["last_flush"]) >= 5.0:
                flush()
                progress_state["last_flush"] = now_mono
            if stats.seen % 64 == 0 or len(batch) == 0:
                _emit_scan_progress(force=True)
            else:
                _emit_scan_progress(force=False)
            if _wait_if_paused(pause_event, cancel_event, flush):
                stats.cancelled = True
                break
        bar.close()
        flush()

        if cancel_event is not None and cancel_event.is_set():
            stats.cancelled = True

        root_dir_errors = stats.dir_errors - dir_errors_before
        if not stats.cancelled and root_dir_errors == 0 and root_path.exists():
            stale = conn.execute(
                "SELECT id, path FROM files "
                "WHERE drive_label = ? AND path NOT IN (SELECT path FROM _inventory_seen)",
                (label,),
            ).fetchall()
            to_delete = [(r["id"],) for r in stale if _is_under_root(r["path"], root_str)]
            if to_delete:
                conn.executemany("DELETE FROM files WHERE id = ?", to_delete)
                conn.commit()
                stats.pruned += len(to_delete)
                log.info(
                    "pruned %d missing file(s) under %s (%s)",
                    len(to_delete),
                    root_str,
                    label,
                )

        conn.execute("DELETE FROM _inventory_seen")
        conn.commit()

        if on_progress is not None:
            on_progress(
                {
                    "phase": "scan",
                    "done": stats.seen,
                    "total": None,
                    "drive_label": label,
                    "errors": stats.dir_errors + stats.file_errors,
                }
            )

        if stats.cancelled:
            break

    flush()
    log.info(
        "inventory complete: %d files seen across %d drive(s)",
        stats.seen,
        len(stats.per_drive),
    )
    return stats
