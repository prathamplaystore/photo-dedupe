"""Back up the files on one drive that have no identical copy on the other.

Typical use: before formatting a drive, copy off everything that would be
lost. A file is "safe" (skipped) if its full_hash also appears under the
reference label -- an identical copy already exists elsewhere. Everything
else is copied into --backup-root, preserving the path relative to
--source-root. For groups of byte-identical files that only exist on the
source drive itself, only one representative per full_hash is copied (the
rest are redundant copies of the same bytes).

Run ``photodedupe scan`` and ``photodedupe hash`` first. Read-only against
the source drives; only writes under --backup-root and the manifest CSV.
Safe to re-run (skips files that already exist at the destination).

Example::

    python scripts/backup_unique_d.py --db dedupe.sqlite \\
        --source-label drive_b --reference-label drive_a \\
        --source-root "D:\\Pictures" --backup-root "C:\\backup\\pictures"
"""

import argparse
import csv
import os
import shutil
import sqlite3

parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
parser.add_argument(
    "--db", default="dedupe.sqlite", help="photodedupe database (default: dedupe.sqlite)"
)
parser.add_argument("--source-label", required=True, help="drive label to back up (e.g. drive_b)")
parser.add_argument(
    "--reference-label",
    required=True,
    help="drive label that counts as already safe (e.g. drive_a)",
)
parser.add_argument("--source-root", required=True, help="root path of the source drive as scanned")
parser.add_argument("--backup-root", required=True, help="folder to copy unique files into")
parser.add_argument(
    "--manifest",
    default="backup_manifest.csv",
    help="CSV log of every copy (default: backup_manifest.csv)",
)
args = parser.parse_args()

conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
conn.row_factory = sqlite3.Row
cur = conn.cursor()

# Files unique by size+quick_hash across the whole dataset -- never collided
# with anything on either drive, so each is inherently distinct content.
cur.execute(
    "SELECT id, path, mtime FROM files WHERE drive_label=? AND full_hash IS NULL",
    (args.source_label,),
)
never_hashed = cur.fetchall()

# Files with a confirmed full_hash that does NOT appear on the reference
# drive -- either duplicated only within the source, or a singleton that
# happened to collide on size+quick_hash with something (rare). Pick one
# representative per hash (earliest mtime = likely closest to the original
# capture).
cur.execute(
    """
    SELECT id, path, mtime, full_hash FROM files
    WHERE drive_label=? AND full_hash IS NOT NULL
      AND full_hash NOT IN (
        SELECT full_hash FROM files WHERE drive_label=? AND full_hash IS NOT NULL
      )
    ORDER BY full_hash, mtime ASC
    """,
    (args.source_label, args.reference_label),
)
seen_hashes = set()
dup_within_source_reps = []
for row in cur.fetchall():
    if row["full_hash"] in seen_hashes:
        continue
    seen_hashes.add(row["full_hash"])
    dup_within_source_reps.append(row)

conn.close()

to_copy = list(never_hashed) + dup_within_source_reps
print(f"Never-hashed (unique) files: {len(never_hashed)}")
print(f"Dup-within-source groups (1 rep each): {len(dup_within_source_reps)}")
print(f"Total files to copy: {len(to_copy)}")

os.makedirs(args.backup_root, exist_ok=True)


def _norm(path):
    # D:/Pictures, D:\Pictures\ and d:\pictures must all name the same folder.
    return os.path.normcase(os.path.abspath(path))


source_root = _norm(args.source_root)
manifest_rows = []
copied = skipped_exists = errors = 0
for row in to_copy:
    src = row["path"]
    try:
        under_root = os.path.commonpath([_norm(src), source_root]) == source_root
    except ValueError:  # different drives
        under_root = False
    if not under_root:
        print(f"WARNING: path not under --source-root, skipping: {src}")
        errors += 1
        continue
    rel = os.path.relpath(
        os.path.abspath(src), os.path.abspath(args.source_root)
    )  # keeps the original casing
    dest = os.path.join(args.backup_root, rel)
    if os.path.exists(dest):
        skipped_exists += 1
        manifest_rows.append((src, dest, "already_backed_up"))
        continue
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    try:
        shutil.copy2(src, dest)
        copied += 1
        manifest_rows.append((src, dest, "copied"))
    except OSError as exc:
        print(f"ERROR copying {src}: {exc}")
        errors += 1
        manifest_rows.append((src, dest, f"error: {exc}"))

with open(args.manifest, "w", newline="", encoding="utf-8") as f:
    w = csv.writer(f)
    w.writerow(["source", "dest", "result"])
    w.writerows(manifest_rows)

print()
print(f"Copied:  {copied}")
print(f"Already present at dest (skipped): {skipped_exists}")
print(f"Errors:  {errors}")
print(f"Manifest: {args.manifest}")
