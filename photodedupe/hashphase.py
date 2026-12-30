"""Phase 2 — exact-duplicate detection via two-tier hashing.

Pass 1 (quick): compute ``quick_hash`` for every not-yet-hashed file.
Pass 2 (full):  compute SHA-256 only for files that collide on
                size_bytes + quick_hash (skipped entirely in ``--quick-only``).

Parallelism uses **threads**, not the ProcessPoolExecutor the spec suggests:
the measured bottleneck here is network read *latency* (~50 ms/file over SMB),
which threads hide well while ``hashlib`` releases the GIL during I/O and large
buffer updates. Processes would add pickling/IPC cost for no CPU gain. Only the
main thread touches SQLite; workers just read files, so there's no cross-thread
DB access.

Resumable: pass 1 selects ``quick_hash IS NULL``, pass 2 selects candidates
with ``full_hash IS NULL``, so an interrupted run continues where it stopped.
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

from .constants import STATUS_HASHED
from .hashing import full_hash, quick_hash

log = logging.getLogger("photodedupe.hash")

BATCH_SIZE = 1000  # DB rows per commit
CHUNK = 64  # files submitted to the pool at a time (bounds memory + pause responsiveness)
DEFAULT_WORKERS = 16  # I/O-latency-bound, so oversubscribe cores freely


@dataclass
class HashStats:
    quick_hashed: int = 0
    full_hashed: int = 0
    errors: int = 0
    quick_only: bool = False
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


def _safe(fn: Callable[[str], str], row: tuple[int, str]) -> tuple[int, str | None]:
    """Run *fn* on a (id, path) row, turning read errors into a None result.

    A single unreadable/corrupt file must never abort a multi-hour pass.
    """
    id_, path = row
    try:
        return id_, fn(path)
    except OSError as exc:
        log.warning("cannot hash %s: %s", path, exc)
        return id_, None


def _parallel(
    rows: Iterable[tuple[int, str]],
    fn: Callable[[str], str],
    workers: int,
) -> Iterator[tuple[int, str | None]]:
    """Yield (id, hash|None), running *fn* over *rows* in a thread pool.

    Submits in fixed-size chunks so at most ``CHUNK`` files are outstanding —
    keeps memory flat over 100k+ rows and lets the caller commit steadily.
    """
    with ThreadPoolExecutor(max_workers=workers) as ex:
        it = iter(rows)
        while True:
            chunk = list(islice(it, CHUNK))
            if not chunk:
                break
            yield from ex.map(lambda r: _safe(fn, r), chunk)


def _run_pass(
    conn,
    rows: list,
    fn: Callable[[str], str],
    column: str,
    workers: int,
    show_progress: bool,
    desc: str,
    *,
    on_progress: Callable[[dict], None] | None = None,
    cancel_event: threading.Event | None = None,
    pause_event: threading.Event | None = None,
) -> tuple[int, int, bool]:
    """Hash *rows* with *fn* and write results into ``files.<column>``.

    Returns ``(written, errors, cancelled)``. Commits in batches so an
    interrupted pass keeps whatever it finished. *column* is a fixed internal
    identifier ('quick_hash' / 'full_hash'), never user input.
    """
    written = 0
    errors = 0
    processed = 0
    cancelled = False
    total = len(rows)
    bar = tqdm(total=total, desc=desc, unit="file", disable=not show_progress)
    batch: list[tuple[str, int]] = []
    update_sql = f"UPDATE files SET {column}=? WHERE id=?"

    def flush() -> None:
        if not batch:
            return
        conn.executemany(update_sql, batch)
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
            for id_, digest in ex.map(lambda r: _safe(fn, r), chunk):
                bar.update(1)
                processed += 1
                if digest is None:
                    errors += 1
                    continue
                batch.append((digest, id_))
                written += 1
                if len(batch) >= BATCH_SIZE:
                    flush()
            if on_progress is not None:
                on_progress({"phase": desc, "done": processed, "total": total, "errors": errors})
    flush()
    bar.close()
    return written, errors, cancelled


# Files that share size_bytes + quick_hash with at least one other file and
# haven't been fully hashed yet — the only ones worth a full SHA-256 read.
_CANDIDATES_SQL = """
SELECT id, path FROM files
WHERE full_hash IS NULL AND quick_hash IS NOT NULL
  AND (size_bytes, quick_hash) IN (
    SELECT size_bytes, quick_hash FROM files
    WHERE quick_hash IS NOT NULL
    GROUP BY size_bytes, quick_hash HAVING COUNT(*) > 1
  )
"""


def run(
    conn,
    *,
    workers: int = DEFAULT_WORKERS,
    quick_only: bool = False,
    show_progress: bool = True,
    on_progress: Callable[[dict], None] | None = None,
    cancel_event: threading.Event | None = None,
    pause_event: threading.Event | None = None,
) -> HashStats:
    """Run Phase 2. In *quick_only* mode, stop after the quick-hash pass."""
    stats = HashStats(quick_only=quick_only)

    # Pass 1: quick-hash everything not yet quick-hashed.
    rows = conn.execute("SELECT id, path FROM files WHERE quick_hash IS NULL").fetchall()
    if rows:
        log.info("quick-hash: %d files", len(rows))
        got, errs, cancelled = _run_pass(
            conn,
            rows,
            quick_hash,
            "quick_hash",
            workers,
            show_progress,
            "quick-hash",
            on_progress=on_progress,
            cancel_event=cancel_event,
            pause_event=pause_event,
        )
        stats.quick_hashed = got
        stats.errors += errs
        if cancelled:
            stats.cancelled = True
            return stats
    else:
        log.info("quick-hash: nothing to do (all files already quick-hashed)")

    if quick_only:
        log.info("quick-only: skipping full SHA-256 pass")
        return stats

    if _wait_if_paused(pause_event, cancel_event):
        stats.cancelled = True
        return stats

    # Pass 2: full SHA-256 only for size+quick_hash collisions.
    rows = conn.execute(_CANDIDATES_SQL).fetchall()
    log.info("full-hash: %d collision candidates", len(rows))
    if rows:
        got, errs, cancelled = _run_pass(
            conn,
            rows,
            full_hash,
            "full_hash",
            workers,
            show_progress,
            "full-hash",
            on_progress=on_progress,
            cancel_event=cancel_event,
            pause_event=pause_event,
        )
        stats.full_hashed = got
        stats.errors += errs
        if cancelled:
            stats.cancelled = True
            return stats

    # Every quick-hashed file has now completed the hashing phase: candidates
    # got a full_hash; the rest are unique by size+quick_hash and never needed
    # one. Advance them all to 'hashed' so later phases know Phase 2 is done.
    conn.execute(
        f"UPDATE files SET status='{STATUS_HASHED}' "
        "WHERE quick_hash IS NOT NULL AND status='scanned'"
    )
    conn.commit()
    return stats


# --- duplicate-group reporting -------------------------------------------------

# Plain row queries grouped in Python rather than GROUP_CONCAT('|'), so
# filenames containing '|' never get split and corrupted.
_GROUPS_QUICK_ROWS_SQL = """
SELECT quick_hash AS key, size_bytes, drive_label, path
FROM files
WHERE quick_hash IS NOT NULL
  AND (size_bytes, quick_hash) IN (
    SELECT size_bytes, quick_hash FROM files
    WHERE quick_hash IS NOT NULL
    GROUP BY size_bytes, quick_hash HAVING COUNT(*) > 1
  )
ORDER BY size_bytes, quick_hash, path
"""

_GROUPS_EXACT_ROWS_SQL = """
SELECT full_hash AS key, size_bytes, drive_label, path
FROM files
WHERE full_hash IS NOT NULL
  AND full_hash IN (
    SELECT full_hash FROM files
    WHERE full_hash IS NOT NULL
    GROUP BY full_hash HAVING COUNT(*) > 1
  )
ORDER BY full_hash, path
"""


def duplicate_groups(conn, *, exact: bool) -> list[dict]:
    """Return duplicate groups, largest wasted-space first.

    *exact* selects full-SHA-256 groups; otherwise size+quick_hash groups.
    """
    sql = _GROUPS_EXACT_ROWS_SQL if exact else _GROUPS_QUICK_ROWS_SQL
    buckets: dict[tuple, dict] = {}
    for row in conn.execute(sql):
        group_id = (row["key"],) if exact else (row["size_bytes"], row["key"])
        bucket = buckets.get(group_id)
        if bucket is None:
            bucket = {
                "key": row["key"],
                "size_bytes": row["size_bytes"],
                "drives": [],
                "paths": [],
            }
            buckets[group_id] = bucket
        bucket["drives"].append(row["drive_label"])
        bucket["paths"].append(row["path"])

    groups = []
    match_type = "exact" if exact else "quick"
    for b in buckets.values():
        n = len(b["paths"])
        if n < 2:
            continue
        wasted = (n - 1) * b["size_bytes"]
        groups.append(
            {
                "match_type": match_type,
                "key": b["key"],
                "size_bytes": b["size_bytes"],
                "count": n,
                "wasted_bytes": wasted,
                "cross_drive": len(set(b["drives"])) > 1,
                "drives": b["drives"],
                "paths": b["paths"],
            }
        )
    groups.sort(key=lambda g: g["wasted_bytes"], reverse=True)
    return groups


def summarize(groups: list[dict]) -> dict:
    """Aggregate stats over duplicate *groups*."""
    return {
        "groups": len(groups),
        "cross_drive_groups": sum(1 for g in groups if g["cross_drive"]),
        "redundant_files": sum(g["count"] - 1 for g in groups),
        "wasted_bytes": sum(g["wasted_bytes"] for g in groups),
    }
