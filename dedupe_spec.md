# Spec: Cross-Drive Photo/Video Duplicate Finder & Organizer

## Goal
Scan two local/external drives (50,000+ files combined), find exact and
near-duplicate photos/videos using file hashes + EXIF/media metadata, and
produce a **review report** — no automatic deletion. The user decides what
to remove after reviewing the report.

## Non-negotiable safety rules
1. **Never delete or move originals automatically.** The tool only
   *recommends*. A separate, explicit "apply" step (run manually, after
   reading the report) does any actual file operations, and even then it
   **moves to a quarantine folder**, never straight to permanent deletion.
2. **Read-only scanning by default.** All scan phases only read files.
3. **Resumable.** With 50k+ files on external drives, expect interruptions
   (drive disconnects, laptop sleep, etc.) — must be able to stop and
   restart without rescanning everything.
4. **Idempotent.** Re-running the scan on unchanged files should be fast
   (skip files already hashed/processed, keyed by path + size + mtime).

## Recommended tech stack
- **Python 3.11+**
- `sqlite3` (stdlib) — source of truth, not in-memory structures. 50k+ rows
  is trivial for SQLite but will blow up RAM if held as Python objects.
- `hashlib` (stdlib) — SHA-256 for exact-duplicate detection
- `exifread` or `Pillow` + `Pillow-HEIF` — EXIF extraction (Pillow-HEIF
  needed for iPhone `.heic` files)
- `imagehash` + `Pillow` — perceptual hashing (pHash) for near-duplicates
  (e.g. a WhatsApp-recompressed copy of the same photo — different bytes,
  same image)
- `ffprobe` (via `ffmpeg`, subprocess) — metadata for video files
  (duration, creation date, codec) since EXIF doesn't apply to video
- `tqdm` — progress bars (important at this scale so the user isn't
  staring at a frozen terminal)
- `concurrent.futures.ProcessPoolExecutor` — parallelize hashing/EXIF
  extraction across CPU cores; I/O from external drives (especially over
  USB) will likely be the bottleneck, not CPU, so tune worker count
  accordingly (start with 4–8, benchmark)

## Phase 1 — Inventory (fast, cheap pass)
Walk both drive roots. For every file matching photo/video extensions
(`.jpg .jpeg .png .heic .heif .webp .gif .bmp .tiff .mp4 .mov .avi .mkv
.3gp`), record into SQLite:

```sql
CREATE TABLE files (
  id INTEGER PRIMARY KEY,
  drive_label TEXT,       -- 'drive_a' / 'drive_b', whatever the user names them
  path TEXT UNIQUE,
  size_bytes INTEGER,
  mtime REAL,
  ext TEXT,
  quick_hash TEXT,        -- hash of first+last 64KB only, fast prefilter
  full_hash TEXT,          -- SHA-256 of entire file, computed lazily (phase 2)
  exif_datetime TEXT,      -- capture date from EXIF, if present
  exif_camera TEXT,
  exif_gps TEXT,
  media_duration REAL,     -- for video
  phash TEXT,               -- perceptual hash, images only
  status TEXT DEFAULT 'scanned'  -- scanned -> hashed -> exif_done -> phash_done
);
CREATE INDEX idx_size ON files(size_bytes);
CREATE INDEX idx_quickhash ON files(quick_hash);
CREATE INDEX idx_fullhash ON files(full_hash);
```

Use `os.walk` or `pathlib.Path.rglob`, `INSERT OR IGNORE` keyed on `path`
so reruns skip already-inventoried files (unless size/mtime changed —
check and re-flag those for re-processing).

**Quick hash**: read first 64KB + last 64KB of each file, hash that. This
lets you group probably-identical files cheaply before paying for a full
read. Only compute `full_hash` (SHA-256 of entire file) for files that
share a `size_bytes` + `quick_hash` with at least one other file — no
point fully hashing a file that's already unique by size.

## Phase 2 — Exact duplicates
```sql
SELECT full_hash, COUNT(*), GROUP_CONCAT(path, '|')
FROM files WHERE full_hash IS NOT NULL
GROUP BY full_hash HAVING COUNT(*) > 1;
```
These are byte-identical files — safe, high-confidence duplicates
regardless of filename or which drive they're on.

## Phase 3 — Metadata extraction
For every file not yet processed (`status < 'exif_done'`):
- Images: extract EXIF `DateTimeOriginal`, camera `Make`/`Model`, GPS if
  present (via `exifread` or `PIL.Image._getexif()` — handle HEIC
  separately with `pillow-heif` registered as a Pillow plugin)
- Video: run `ffprobe -v quiet -print_format json -show_format
  -show_streams <file>`, parse `format.tags.creation_time` and
  `format.duration`
- Handle missing/corrupt EXIF gracefully — many WhatsApp-forwarded images
  strip EXIF entirely, so expect a lot of NULLs. Don't treat that as an
  error.

## Phase 4 — Near-duplicate detection (perceptual)
For images only, once `phash` is populated for a file, compare against
other files with `phash` set:
```python
import imagehash

hash1 = imagehash.hex_to_hash(row1.phash)
hash2 = imagehash.hex_to_hash(row2.phash)
distance = hash1 - hash2  # Hamming distance
```
- **Distance 0**: visually identical (but different bytes — e.g. one is a
  WhatsApp-recompressed copy of the other)
- **Distance 1–5**: near-identical, worth flagging (minor edits, different
  compression, slight crop)
- **Distance >10**: probably different images, don't flag

To avoid an O(n²) comparison across 50k images, bucket first: only compare
images whose EXIF `exif_datetime` (or file `mtime` if EXIF absent) falls
within, say, a 24-hour window of each other, OR whose `size_bytes` is
within 20% of each other. Only run pHash comparison within those
candidate buckets.

## Phase 5 — Duplicate grouping & "keep" recommendation
For each duplicate group (from Phase 2 exact-match or Phase 4
near-match), recommend which copy to KEEP using this priority order:
1. Prefer the copy **with EXIF data** over one without (WhatsApp copies
   usually lack EXIF — the original camera file is more likely to have
   it)
2. Prefer **larger file size** (usually higher resolution / less
   compression)
3. Prefer the copy **not in a folder named like** `WhatsApp`,
   `Telegram`, `Downloads`, `Cache`, `.thumbnails` (string-match, case
   insensitive) — these are almost always the redundant copy
4. If still tied, prefer the **earlier `mtime`** (more likely the
   original)

Output a `recommended_keep` path and `recommended_remove` path(s) per
group — but this is a *suggestion field in the report*, not an action.

## Phase 6 — Report
Generate a CSV (and optionally an HTML page with thumbnails, since 50k
files as a flat CSV is hard to eyeball) with one row per duplicate group:

| group_id | match_type (exact/near) | file_count | total_wasted_space | recommended_keep | files_to_review | phash_distance (if near) |

Sort by `total_wasted_space` descending so the user sees the highest-value
cleanup opportunities first.

## Phase 7 — Apply (separate script, run manually after review)
Takes the report (possibly hand-edited by the user to override
recommendations) and:
- Moves (never deletes) `recommended_remove` files into a
  `_duplicates_review/<original_relative_path>/` folder on whichever
  drive they came from
- Logs every move to a manifest file (`applied_log.csv`) with
  timestamp, original path, new path — so it's fully reversible
- User empties the quarantine folder manually once satisfied

## CLI shape (suggested)
```
photodedupe scan --drive-a /Volumes/DriveA --drive-b /Volumes/DriveB --db dedupe.sqlite
photodedupe hash --db dedupe.sqlite --workers 6
photodedupe metadata --db dedupe.sqlite --workers 6
photodedupe phash --db dedupe.sqlite --workers 6
photodedupe report --db dedupe.sqlite --out report.csv --html report.html
photodedupe apply --db dedupe.sqlite --report report.csv --quarantine-dir _duplicates_review
```
Each subcommand should be independently resumable and print progress via
`tqdm`.

## Performance notes for 50k+ files
- Full SHA-256 of every file is unnecessary and slow — the quick-hash
  prefilter in Phase 1 should eliminate the majority of files (anything
  unique by size never needs full hashing).
- Batch SQLite writes (`executemany`, commit every N rows, not per-row) —
  per-row commits will be a major bottleneck at this scale.
- If both drives are external (USB/SD), sequential reads will likely be
  I/O-bound, not CPU-bound — benchmark worker count rather than assuming
  more parallelism helps.
- Log progress and errors to a file, not just stdout, so a multi-hour scan
  on 50k files can be audited afterward if something looks wrong.

## Known edge cases to handle
- `.heic`/`.heif` (iPhone default) needs `pillow-heif` registered before
  `PIL.Image.open` will read it
- Live Photos (`.heic` + companion `.mov` with matching filename) —
  probably out of scope for v1, but worth a comment in code so it's not
  silently mis-flagged as an unrelated duplicate
- Screenshots (no EXIF, no camera data) will only be caught by exact-hash
  or pHash matching, not metadata matching
- Corrupt/truncated files — wrap all file reads in try/except, log and
  skip rather than crashing a multi-hour scan
