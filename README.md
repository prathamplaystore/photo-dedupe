# photodedupe (exact and similar - fully offline duplicate finder)

Clean up duplicate photos and blurry WhatsApp copies across your folders and external drives — safely, offline, and without touching a terminal.

![photodedupe local web UI comparing an original photo against a smaller WhatsApp copy](docs/web-ui-review.png)

### Download the free desktop app

| Platform | Download | Works on |
|---|---|---|
| **Mac** (Apple Silicon) | **[Download for Mac](https://github.com/prathamplaystore/photo-dedupe/releases/latest)** (`photodedupe-macos-arm64.zip`, 37 MB) | Apple Silicon (M1–M4 or newer), macOS 14 Sonoma, 15 Sequoia, 26 Tahoe or newer. Not Intel Macs or macOS 13 and older. |
| **Windows** (64-bit) | **[Download for Windows](https://github.com/prathamplaystore/photo-dedupe/releases/latest)** (`photodedupe-windows-x64.zip`, 67 MB) | 64-bit Windows 10 or 11. No installer or admin rights needed. |

Unzip the download and open `photodedupe`. It launches locally and opens right in your web browser.

---

## First time opening an unsigned app

Because this free open-source app is not yet code-signed with a paid developer certificate, your computer will show a one-time warning the first time you open it:

### On Mac
1. Unzip `photodedupe-macos-arm64.zip` and move `photodedupe.app` to Applications (or keep it on your Desktop).
2. **Right-click** `photodedupe.app` and click **Open**, then click **Open** in the popup.
3. If macOS still blocks it (macOS Sequoia+), open **System Settings → Privacy & Security**, scroll down to *photodedupe was blocked*, and click **Open Anyway**.

### On Windows
1. Right-click `photodedupe-windows-x64.zip` and click **Extract All…**.
2. Open the extracted `photodedupe` folder and double-click `photodedupe.exe`.
3. In the blue *Windows protected your PC* popup, click **More info**, then click **Run anyway**.

### Scanning photos from an Android phone or iPhone
Windows and Mac treat plugged-in phones as media devices (MTP/PTP) with no normal drive letter, and Windows Phone Link (`CrossDevice`) folders are virtual shortcuts that show 0 files.
- **Easiest (Mac & Windows):** Copy `DCIM` / `Pictures` / WhatsApp folders from your phone to a folder on your computer or external drive over USB first *(on Android, keep **Convert images and videos** OFF; on iPhone, set **Settings → Photos → Transfer to Mac or PC → Keep Originals**)*.
- **Direct scan on Windows without copying (Android):** Turn on **USB debugging** and install free open-source **Dokan** + **AndroidDrive** so your phone mounts as a real drive letter (e.g. `E:\`), then pick `E:\DCIM` and `E:\Pictures` with **Settings → Drive speed → Gentle for USB (4)**.

---

## What it does to your photos (and what it never does)

- **Never deletes a single photo.** Scanning is 100% read-only — your folders are never touched until you review and click **Move to quarantine**.
- **Reversible quarantine + one-click Undo.** Approved extras are moved into a `_duplicates_review` folder on the same drive they came from, with an immediate log. Click **Undo last move** anytime (even after closing the app) to put every file back in its exact original spot. Every group is guaranteed to keep at least one copy.
- **Catches exact copies AND smaller WhatsApp copies.** Finds byte-identical duplicates (photos and videos) as well as different-size recompressed photos — like a 4 MB camera photo and a 180 KB WhatsApp forward saved months later (including iPhone `.heic` and rotated portrait photos). *(Near-duplicate matching covers photos; videos are matched byte-for-byte.)*
- **Explains why it picked each keeper.** Prefers the copy with camera date/details, then the larger file, then one not inside `WhatsApp` / `Telegram` / `Downloads` / `Cache`, then one filed in a named album over `DCIM` / `Camera Roll` / `Screenshots`, then the older file. You can swap any photo with **Keep this instead**, skip any group, or use the double-confirmed bulk choice (**Keep all originals** or **Keep all smaller / compressed copies**).
- **Resumable across huge drives.** Built for 100,000+ files across 1, 2, 3, or more folders and external drives. Pause or unplug a drive anytime and click **Resume** later.
- **Optional Settings drawer.** Good defaults work out of the box; click **Settings** in the top bar anytime to adjust photo similarity (`Strict 4` / `Balanced 7` / `Loose 10`), USB vs. SSD drive speed, or switch to exact-copies-only.

---

## 100% offline and private

- **Zero cloud uploads, zero AI/LLM APIs, zero tracking.** Everything runs on your own computer.
- The local web UI listens only on your machine (`127.0.0.1`) with a private per-session token.
- Your scan database, thumbnails, logs, and quarantine manifests stay strictly on your machine.

---

## How it started

photodedupe began on **2 July 2026** with an ordinary problem: an old drive full of family photos that needed formatting, and no idea which files already existed on the laptop. Years of phone backups, WhatsApp forwards, and "just in case" copies meant the same picture existed five times under five names.

The first version compared ~103,000 files across two locations and found **10 GB** of duplicates inside an already "organised" backup folder — about a third of them smaller recompressed copies a byte-for-byte checker missed. The rule from day one: **a tool like this should never be the one that deletes your photos.** It recommends; you decide.

---

## Prefer the terminal?

You can still install and run everything from Python (3.11+) — or grab the original command-line-only release at **[v1.0.0](https://github.com/prathamplaystore/photo-dedupe/releases/tag/v1.0.0)**.

### Install with Python

```bash
pip install git+https://github.com/prathamplaystore/photo-dedupe
photodedupe ui          # launches the local web UI in your browser
photodedupe --help      # see all CLI subcommands
```

This installs Pillow, `pillow-heif` (iPhone `.heic`), and `imagehash`. For video dates and durations, install [ffmpeg](https://ffmpeg.org/) so `ffprobe` is on your `PATH`; without it, videos are still matched byte-for-byte.

### CLI pipeline

Run the steps in order. Each reads and updates `dedupe.sqlite` (change it with `--db`):

```bash
# 1. Inventory one or more folders (pass only --drive-a for a single folder)
photodedupe scan --drive-a "E:\Photos" --drive-b "F:\Backup" --label-a laptop --label-b external

# 2. Exact duplicates
photodedupe hash

# 3. EXIF / video metadata (used to pick which copy to keep)
photodedupe metadata

# 4. Near duplicates (default max-distance: 7; use 4 for strict or 10 for loose)
photodedupe phash

# 5. Review report, biggest wins first
photodedupe report --out report.csv

# 6. Move approved duplicates to _duplicates_review (never deletes)
photodedupe apply --exact-only --dry-run   # preview exact duplicates first
photodedupe apply --exact-only             # or --report report.csv / UI approvals

# Undo the latest quarantine batch
photodedupe apply --undo
```

### Extra scripts (from a cloned repo)

- `scripts/name_size_match.py`: groups files by filename + size with no hashing, for a quick first look.
- `scripts/backup_unique_d.py`: before formatting a drive, copies off every file that has no identical copy on the other drive (run `scan` and `hash` first).

---

## Develop & contribute

```bash
git clone https://github.com/prathamplaystore/photo-dedupe
cd photo-dedupe
python -m venv .venv
.venv/bin/pip install -e ".[dev]"      # Windows: .venv\Scripts\pip install -e ".[dev]"
.venv/bin/python -m pytest
```

Design notes live in [dedupe_spec.md](dedupe_spec.md) and `docs/sdlc/`. Contributions, bug reports, and macOS/Linux feedback are very welcome — see [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT. See [LICENSE](LICENSE).
