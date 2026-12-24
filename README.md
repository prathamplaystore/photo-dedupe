# photodedupe

Find duplicate photos and videos across two drives (or inside one folder) and get a
review report telling you which copy to keep. Built for big collections: it has been run
on 100,000+ files.

**It never deletes or moves anything.** Every scan is read-only. The output is a CSV you
read and act on yourself.

## How it started

photodedupe began on **2 July 2026** with a very ordinary problem: an old drive full of
family photos that needed formatting, and no idea which of its files already existed
on the laptop. Years of phone backups, WhatsApp forwards and "just in case" copies meant
the same picture could exist five times under five names.

The first version was written over two days to answer one question: *what would I lose
if I wiped this drive?* It compared about 103,000 files across the two locations, and
copied off only what truly existed nowhere else. Pointed at a single "organised" backup
folder of 11,000 files afterwards, it found **10 GB** of duplicates, about a third of
them near copies that a byte-for-byte checker would have missed.

The rule from day one: **a tool like this should never be the one that deletes your
photos.** It recommends; you decide.

It's shared here because almost everyone has this problem, and it's a long way from
finished. That's where you come in.

## What it finds

- **Exact duplicates:** byte-identical files, by SHA-256. A cheap size + quick-hash
  prefilter means most files never need a full read.
- **Near duplicates:** the same picture with different bytes, such as a WhatsApp-recompressed
  copy, a slight crop or a re-save. Found by perceptual hash (pHash).
- **Which copy to keep:** per group it prefers the copy with EXIF data, then the larger
  file, then one *not* in a `WhatsApp` / `Telegram` / `Downloads` / `Cache` folder, then
  one you filed into a named folder over one still in `DCIM` / `Camera Roll` /
  `Screenshots`, then the older one.

Everything lives in one SQLite file, so every step is resumable: unplug the drive, put
the laptop to sleep, rerun the command and it carries on where it stopped.

## Install

Python 3.11 or newer.

```bash
pip install git+https://github.com/prathamplaystore-svg/photo-dedupe
photodedupe --help
```

This brings Pillow, pillow-heif (iPhone `.heic`), imagehash and exifread with it. For video metadata, install
[ffmpeg](https://ffmpeg.org/) so `ffprobe` is on your PATH; without it videos are still
hashed, just without dates and durations.

## Use

Run the steps in order. Each one reads and updates `dedupe.sqlite` (change it with `--db`).

```bash
# 1. Inventory both drives (or pass only --drive-a for a single folder)
photodedupe scan --drive-a "E:\Photos" --drive-b "F:\Backup" --label-a laptop --label-b external

# 2. Exact duplicates
photodedupe hash

# 3. EXIF / video metadata (used to pick which copy to keep)
photodedupe metadata

# 4. Near duplicates
photodedupe phash

# 5. The review report, biggest wins first
photodedupe report --out report.csv
```

Add `-v` to see progress logs in the console. Full logs are always written next to the
database. `--workers` tunes parallelism; reading from USB drives is usually the
bottleneck, so more workers don't always help.

### The report

One row per duplicate group, sorted by space you'd get back:

| column | meaning |
|---|---|
| `match_type` | `exact` or `near` |
| `file_count`, `wasted_bytes` | copies in the group, space held by the extras |
| `min_distance`, `max_distance` | pHash distance for near matches (0 = visually identical) |
| `cross_drive` | whether the copies are on different drives |
| `recommended_keep`, `recommended_remove` | the suggestion; it's yours to override |
| `all_paths` | every file in the group |

Each file appears in at most one place to remove. Byte-identical copies are settled in
their `exact` row; a `near` row then compares the kept copy against visually similar,
*different* files, so the rows never contradict each other.

Open it in a spreadsheet, check the groups, and remove what you agree with. An `apply`
command that moves (never deletes) the extras into a quarantine folder is planned but not
built yet.

## Extra scripts

- `scripts/name_size_match.py`: groups files by filename + size with no hashing, for a
  quick first look.
- `scripts/backup_unique_d.py`: before formatting a drive, copies off every file that has
  no identical copy on the other drive. Needs `scan` and `hash` first.

Both take `--help`.

## Privacy

The database, logs and reports contain your file names and folder paths. They stay on
your machine. The `.gitignore` keeps them out of git, so don't force-add them.

## Develop

```bash
git clone https://github.com/prathamplaystore-svg/photo-dedupe
cd photo-dedupe
python -m venv .venv
.venv/bin/pip install -e ".[dev]"      # Windows: .venv\Scripts\pip install -e ".[dev]"
.venv/bin/python -m pytest
```

The design and the reasoning behind it are in [dedupe_spec.md](dedupe_spec.md).

## Help make it better

Contributions are very welcome, from a typo fix to a whole new phase. Good places to start:

- **`apply` command:** move the duplicates you've approved into a quarantine folder, with
  a log so every move can be undone (designed in the spec, not built yet).
- **HTML report with thumbnails:** a CSV of 5,000 groups is hard to eyeball.
- **macOS and Linux:** it was built and tested on Windows. Reports from other systems,
  and fixes, are especially useful.
- **Live Photos:** handle the `.heic` + `.mov` pairs iPhones create.
- **Video near-duplicates:** today only images get perceptual hashing.
- **Speed:** better defaults for USB and network drives.

Open an issue to discuss an idea or report a bug, or send a pull request. See
[CONTRIBUTING.md](CONTRIBUTING.md) for the short version of how. If you used photodedupe
on your own collection, an issue saying how many files and how it went helps too.

## License

MIT. See [LICENSE](LICENSE).
