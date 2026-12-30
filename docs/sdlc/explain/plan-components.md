Feature: local-web-ui

This diagram maps every component in the `local-web-ui` plan and how folders, previews, scan records, user choices, and quarantined files move between them entirely offline.
Every scan and preview stays strictly read-only through one local database that keys approvals to exact photo sets, and only the quarantine mover touches your drives—always keeping at least one verified original and moving extras on the same drive with undo.
The plan does not yet specify whether Settings re-grouping and decision saves share the background runner's single write lock (or block during an active scan), nor what size or file-count limit bounds the thumbnail cache folder.

```mermaid
flowchart TD
    A["App launcher or terminal"] -->|"starts app and opens page"| C["Local web server"]
    A -->|"runs direct move or undo"| K["Quarantine and undo mover"]
    B["Local browser window"] -->|"sends clicks and choices"| C
    C -->|"shows pages, progress, and previews"| B
    C -->|"asks for real folder path"| D["System folder picker"]
    D -->|"returns chosen folder path"| C
    C -->|"requests photo preview"| E["Thumbnail maker"]
    E -->|"reads original photo"| L["Your photo folders and drives"]
    E -->|"saves and reuses previews"| F["Thumbnail cache folder"]
    C -->|"starts, pauses, or resumes scan"| G["Background scan runner"]
    C -->|"reads groups and saves choices"| J["Local database"]
    C -->|"re-groups on settings change"| I["Similar photo matcher and grouper"]
    G -->|"runs read-only scan steps"| H["File finder and exact matcher"]
    H -->|"reads files and photo dates"| L
    H -->|"saves file records"| J
    G -->|"matches similar photos and ranks keepers"| I
    I -->|"reads records and writes groups"| J
    C -->|"runs approved move or undo"| K
    K -->|"checks approvals and logs moves"| J
    K -->|"verifies originals and restores on undo"| L
    K -->|"moves approved extras and writes log"| M["Same-drive quarantine folder"]
```

## Components and roles

- **App launcher or terminal (`photodedupe/ui_launcher.py`, `photodedupe/cli.py`)** — Starts the local web UI and opens the user's default browser (handling packaged Mac/Windows app launches with no console window), or runs direct command-line actions like `photodedupe apply` and `--undo` (`plan.md:138,147`).
- **Local browser window (`photodedupe/ui_assets/index.html`, `styles.css`, `app.js`)** — Runs the offline 4-step guided wizard, side-by-side focus review cards, 2-button bulk choice with double confirmation, and tucked-away Settings drawer (`plan.md:121,148-150`).
- **Local web server (`photodedupe/ui_server.py`)** — Listens only on `127.0.0.1`, guards every page and API call with host and session-token checks, serves the UI and thumbnails by numeric ID only, and routes user actions to the database, runner, picker, and quarantine mover (`plan.md:112-122`).
- **System folder picker (`photodedupe/ui_server.py`, `photodedupe/cli.py --pick-folder`)** — Runs a short-lived native macOS/Windows dialog in a separate process to return real disk paths that browsers cannot read on their own, with manual path entry as a fallback (`plan.md:20,122,126`).
- **Thumbnail maker and cache (`photodedupe/thumbs.py`, `.photodedupe_thumbs/`)** — Reads original photos (including iPhone `.heic` and rotated portraits), generates upright JPEG previews (or a video placeholder), and caches them on disk next to the database (`plan.md:106-110`).
- **Background scan runner (`photodedupe/runner.py`)** — Runs the four scan phases in order on a single background writer thread, supports pause/resume/cancel between small chunks, and pauses cleanly with a plain message if an external drive disconnects (`plan.md:78-81,104`).
- **File finder and exact matcher (`inventory.py:82-112`, `hashphase.py:167-218`, `exif_extract.py:51-111`, `metadataphase.py:73-116`)** — Walks chosen folders read-only while skipping system files, junctions, macOS `._*` files, and `_duplicates_review/`, fingerprints byte-identical copies safely even with `|` in names, and records camera dates without mislabeling disconnected drives (`plan.md:59-62`).
- **Similar photo matcher and grouper (`phashphase.py:54-56,143-239`, `reportphase.py:79-216`)** — Matches smaller or recompressed copies (such as WhatsApp forwards and rotated portraits) without chaining unrelated photos, builds duplicate groups with plain keeper reasons, and re-groups immediately when similarity sensitivity or keep strategy changes (`plan.md:24-25,63-64,122`).
- **Local database (`photodedupe/db.py:39-52`)** — Central SQLite v2 store for scanned files, folder roots, settings, duplicate groups, approvals keyed by member-path hash (`group_key` rather than list position), and quarantine history (`plan.md:83-104`).
- **Quarantine and undo mover (`photodedupe/quarantine.py`)** — Before moving any file, checks that the keeper still exists, is not the same physical file, and has not changed since scanning; moves approved extras without overwriting into the same-drive quarantine folder, logs every move immediately to the database and `applied_log.csv`, and restores files safely on Undo (`plan.md:66-76`).
- **Your photo folders and same-drive quarantine folder (`<source_root>/_duplicates_review/`)** — Your original folders stay read-only until you confirm Quarantine; moved extras stay on the same drive under `_duplicates_review/` alongside `applied_log.csv`, and nothing is ever permanently deleted (`plan.md:67,73-74`, `scope.md:19`).
