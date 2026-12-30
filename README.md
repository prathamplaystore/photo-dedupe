# photodedupe

Find duplicate photos and videos across two drives (or inside one folder) and get a
review report telling you which copy to keep. Built for big collections: it has been run
on 100,000+ files.

**It never deletes anything.** Every scan is read-only. You review duplicate groups
visually in a local offline web UI (or in a CSV), and approving extras only **moves** them
into a reversible `_duplicates_review` quarantine folder with one-click Undo.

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
- **Near duplicates (including different-size WhatsApp copies):** the same picture with
  different bytes, file sizes, or dates — such as a 4 MB camera original and a 180 KB
  WhatsApp-recompressed copy saved months later (including rotated portrait photos). Found
  by perceptual hash (default sensitivity `7`; configurable `Strict 4 / Balanced 7 / Loose 10`
  in Settings or `--max-distance`).
- **Which copy to keep:** per group it prefers the copy with EXIF data, then the larger
  file, then one *not* in a `WhatsApp` / `Telegram` / `Downloads` / `Cache` folder, then
  one you filed into a named folder over one still in `DCIM` / `Camera Roll` /
  `Screenshots`, then the older one. (Or swap any group — or choose **Keep all smaller /
  compressed copies** with a double confirmation.)
- **Reversible quarantine & undo:** approved copies move into `_duplicates_review` on the
  same drive they came from, with an immediate log so Undo puts every file back.

Everything lives in one SQLite file, so every step is resumable: unplug the drive, put
the laptop to sleep, rerun the command (or click Resume) and it carries on where it stopped.

## Quick start: Local Web UI (Mac & Windows)

### Option A — Download (no terminal needed)

Download `photodedupe-macos-arm64.zip` (Apple Silicon Mac) or `photodedupe-windows-x64.zip`
(Windows) from [GitHub Releases](https://github.com/prathamplaystore/photo-dedupe/releases),
unzip it, and open `photodedupe`. It launches 100% locally in your web browser.

Because these open-source builds are unsigned, your OS shows a one-time warning on first launch:
- **macOS:** Right-click `photodedupe.app` → **Open** → **Open** (on newer macOS, also check
  *System Settings → Privacy & Security → Open Anyway*).
- **Windows:** In the SmartScreen popup, click **More info** → **Run anyway**.

### Option B — Install with Python

Python 3.11 or newer.

```bash
pip install git+https://github.com/prathamplaystore/photo-dedupe
photodedupe ui
```

This brings Pillow, pillow-heif (iPhone `.heic`), and imagehash with it. For video metadata, install
[ffmpeg](https://ffmpeg.org/) so `ffprobe` is on your PATH; without it videos are still
matched byte-for-byte, just without dates and durations.

## Use from the command line

Run the steps in order (or use `photodedupe ui` to run them all with visual review). Each
command reads and updates `dedupe.sqlite` (change it with `--db`).

```bash
# 1. Inventory both drives (or pass only --drive-a for a single folder)
photodedupe scan --drive-a "E:\Photos" --drive-b "F:\Backup" --label-a laptop --label-b external

# 2. Exact duplicates
photodedupe hash

# 3. EXIF / video metadata (used to pick which copy to keep)
photodedupe metadata

# 4. Near duplicates (default max-distance: 7; use 4 for strict or 10 for loose)
photodedupe phash

# 5. The review report, biggest wins first
photodedupe report --out report.csv

# 6. Move approved duplicates to _duplicates_review (never deletes)
photodedupe apply --exact-only --dry-run   # preview exact duplicates first
photodedupe apply --exact-only             # or --report report.csv / UI approvals

# Undo the latest quarantine batch
photodedupe apply --undo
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

Open the report in a spreadsheet (or launch `photodedupe ui` for side-by-side thumbnail
review), check the groups, and run `photodedupe apply` (or click **Move to quarantine** in
the UI) to move approved extras into `_duplicates_review` with full Undo support.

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
git clone https://github.com/prathamplaystore/photo-dedupe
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
