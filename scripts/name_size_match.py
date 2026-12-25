"""Group files that share a filename (case-insensitive) and exact size.

A cheap, hash-free view of likely duplicates, straight from the inventory
written by ``photodedupe scan``. Read-only against the database.

Example::

    python scripts/name_size_match.py --db dedupe.sqlite --out name_size_matches.csv
"""

import argparse
import csv
import ntpath
import sqlite3

parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
parser.add_argument(
    "--db", default="dedupe.sqlite", help="photodedupe database (default: dedupe.sqlite)"
)
parser.add_argument(
    "--out", default="name_size_matches.csv", help="CSV to write (default: name_size_matches.csv)"
)
args = parser.parse_args()
DB = args.db
OUT = args.out

uri = f"file:{DB}?mode=ro&immutable=0"
conn = sqlite3.connect(uri, uri=True)
cur = conn.cursor()

groups = {}  # (lower_name, size) -> dict
for path, size, drive in cur.execute("SELECT path, size_bytes, drive_label FROM files"):
    if path is None or size is None:
        continue
    fname = ntpath.basename(path)
    key = (fname.lower(), size)
    g = groups.get(key)
    if g is None:
        g = {"filename": fname, "size": size, "paths": [], "drives": set()}
        groups[key] = g
    g["paths"].append(path)
    if drive is not None:
        g["drives"].add(drive)

conn.close()

rows = []
for g in groups.values():
    count = len(g["paths"])
    if count < 2:
        continue
    wasted = (count - 1) * g["size"]
    drives = sorted(g["drives"])
    cross = len(drives) > 1
    rows.append(
        {
            "filename": g["filename"],
            "size_bytes": g["size"],
            "count": count,
            "wasted_bytes": wasted,
            "cross_drive": cross,
            "drives": "; ".join(drives),
            "paths": " | ".join(g["paths"]),
        }
    )

rows.sort(key=lambda r: r["wasted_bytes"], reverse=True)

cols = ["filename", "size_bytes", "count", "wasted_bytes", "cross_drive", "drives", "paths"]
with open(OUT, "w", newline="", encoding="utf-8") as f:
    w = csv.DictWriter(f, fieldnames=cols)
    w.writeheader()
    w.writerows(rows)

total_groups = len(rows)
cross_groups = sum(1 for r in rows if r["cross_drive"])
redundant = sum(r["count"] - 1 for r in rows)
total_wasted = sum(r["wasted_bytes"] for r in rows)

print(f"Total matching groups (name+size, count>1): {total_groups}")
print(f"Cross-drive groups:                          {cross_groups}")
print(f"Total redundant files (sum count-1):         {redundant}")
print(f"Total wasted_bytes: {total_wasted} ({total_wasted / (1024**3):.2f} GB)")
print()
print("First 10 data rows:")
for r in rows[:10]:
    print(
        f"  {r['filename']} | size={r['size_bytes']} | count={r['count']} | "
        f"wasted={r['wasted_bytes']} | cross={r['cross_drive']} | drives={r['drives']}"
    )
