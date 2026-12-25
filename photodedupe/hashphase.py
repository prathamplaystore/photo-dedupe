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
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import islice

from tqdm import tqdm

from .constants import STATUS_HASHED
from .hashing import full_hash, quick_hash

log = logging.getLogger("photodedupe.hash")

BATCH_SIZE = 1000  # DB rows per commit
CHUNK = 2000  # files submitted to the pool at a time (bounds memory)
DEFAULT_WORKERS = 16  # I/O-latency-bound, so oversubscribe cores freely


@dataclass
class HashStats:
    quick_hashed: int = 0
    full_hashed: int = 0
    errors: int = 0
    quick_only: bool = False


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
) -> int:
    """Hash *rows* with *fn* and write results into ``files.<column>``.

    Returns the number of successfully hashed files. Commits in batches so an
    interrupted pass keeps whatever it finished. *column* is a fixed internal
    identifier ('quick_hash' / 'full_hash'), never user input.
    """
    written = 0
    bar = tqdm(total=len(rows), desc=desc, unit="file", disable=not show_progress)
    batch: list[tuple[str, int]] = []
    update_sql = f"UPDATE files SET {column}=? WHERE id=?"
    for id_, digest in _parallel([(r["id"], r["path"]) for r in rows], fn, workers):
        bar.update(1)
        if digest is None:
            continue
        batch.append((digest, id_))
        written += 1
        if len(batch) >= BATCH_SIZE:
            conn.executemany(update_sql, batch)
            conn.commit()
            batch.clear()
    if batch:
        conn.executemany(update_sql, batch)
        conn.commit()
    bar.close()
    return written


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
) -> HashStats:
    """Run Phase 2. In *quick_only* mode, stop after the quick-hash pass."""
    stats = HashStats(quick_only=quick_only)

    # Pass 1: quick-hash everything not yet quick-hashed.
    rows = conn.execute("SELECT id, path FROM files WHERE quick_hash IS NULL").fetchall()
    if rows:
        log.info("quick-hash: %d files", len(rows))
        got = _run_pass(conn, rows, quick_hash, "quick_hash", workers, show_progress, "quick-hash")
        stats.quick_hashed = got
        stats.errors += len(rows) - got
    else:
        log.info("quick-hash: nothing to do (all files already quick-hashed)")

    if quick_only:
        log.info("quick-only: skipping full SHA-256 pass")
        return stats

    # Pass 2: full SHA-256 only for size+quick_hash collisions.
    rows = conn.execute(_CANDIDATES_SQL).fetchall()
    log.info("full-hash: %d collision candidates", len(rows))
    if rows:
        got = _run_pass(conn, rows, full_hash, "full_hash", workers, show_progress, "full-hash")
        stats.full_hashed = got
        stats.errors += len(rows) - got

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

# In quick-only mode we group by the prefilter key (size + quick_hash); after a
# full run we group by the authoritative full_hash.
_GROUPS_QUICK_SQL = """
SELECT size_bytes, quick_hash AS key, COUNT(*) AS n,
       GROUP_CONCAT(drive_label, '|') AS drives,
       GROUP_CONCAT(path, '|') AS paths
FROM files
WHERE quick_hash IS NOT NULL
GROUP BY size_bytes, quick_hash
HAVING COUNT(*) > 1
ORDER BY (COUNT(*) - 1) * size_bytes DESC
"""

_GROUPS_EXACT_SQL = """
SELECT size_bytes, full_hash AS key, COUNT(*) AS n,
       GROUP_CONCAT(drive_label, '|') AS drives,
       GROUP_CONCAT(path, '|') AS paths
FROM files
WHERE full_hash IS NOT NULL
GROUP BY full_hash
HAVING COUNT(*) > 1
ORDER BY (COUNT(*) - 1) * size_bytes DESC
"""


def duplicate_groups(conn, *, exact: bool) -> list[dict]:
    """Return duplicate groups, largest wasted-space first.

    *exact* selects full-SHA-256 groups; otherwise size+quick_hash groups.
    """
    sql = _GROUPS_EXACT_SQL if exact else _GROUPS_QUICK_SQL
    groups = []
    for row in conn.execute(sql):
        paths = row["paths"].split("|")
        drives = row["drives"].split("|")
        wasted = (row["n"] - 1) * row["size_bytes"]
        groups.append(
            {
                "match_type": "exact" if exact else "quick",
                "key": row["key"],
                "size_bytes": row["size_bytes"],
                "count": row["n"],
                "wasted_bytes": wasted,
                "cross_drive": len(set(drives)) > 1,
                "drives": drives,
                "paths": paths,
            }
        )
    return groups


def summarize(groups: list[dict]) -> dict:
    """Aggregate stats over duplicate *groups*."""
    return {
        "groups": len(groups),
        "cross_drive_groups": sum(1 for g in groups if g["cross_drive"]),
        "redundant_files": sum(g["count"] - 1 for g in groups),
        "wasted_bytes": sum(g["wasted_bytes"] for g in groups),
    }
