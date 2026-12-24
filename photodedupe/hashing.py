"""Content hashing primitives (Phase 2).

Two tiers, per the spec:

* ``quick_hash`` — a cheap prefilter over the first+last 64 KB of a file. Two
  files that differ almost always differ in these bytes, so this groups
  probably-identical files without paying to read them whole. Uses BLAKE2b
  (fast, non-cryptographic need — this is only a prefilter).
* ``full_hash`` — SHA-256 of the entire file, the high-confidence exact-match
  signal. Computed lazily, only for files that already collide on
  size + quick_hash (see hashphase).

Both stream in bounded chunks so a multi-GB video never lands in RAM.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

QUICK_BYTES = 64 * 1024  # first 64 KB + last 64 KB
_FULL_CHUNK = 1 << 20  # 1 MiB streaming reads for SHA-256


def quick_hash(path: str | Path) -> str:
    """BLAKE2b of the first and last :data:`QUICK_BYTES` of *path*.

    For files <= 64 KB the head *is* the whole file and no tail is read. For
    files between 64 and 128 KB the head/tail ranges overlap — harmless, since
    the hash only needs to be deterministic, not minimal.
    """
    h = hashlib.blake2b(digest_size=16)
    with open(path, "rb") as f:
        head = f.read(QUICK_BYTES)
        h.update(head)
        if len(head) == QUICK_BYTES:
            # File might be larger; hash the tail too (one seek).
            size = f.seek(0, 2)
            if size > QUICK_BYTES:
                f.seek(size - QUICK_BYTES)
                h.update(f.read(QUICK_BYTES))
    return h.hexdigest()


def full_hash(path: str | Path, chunk: int = _FULL_CHUNK) -> str:
    """SHA-256 of the entire file, streamed in *chunk*-sized reads."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(chunk), b""):
            h.update(block)
    return h.hexdigest()
