Feature: local-web-ui
Users: Everyday Mac/Windows photo cleaners (primary) and returning CLI users (secondary)
Voice: Calm, plain, reassuring — no jargon (never delete/SHA-256/pHash/SQLite/EXIF tags)
Layout: Guided 4-step wizard + one-group-at-a-time focus card (Wireframe A)
Bulk review: Exact copies + 2-button Smaller & Similar (Keep originals / Keep smaller) with double-confirmation modal
Visual direction: Look B — Crisp Studio Lightbox (cool slate canvas, cobalt actions, dark photo mats)
Next stage: /plan

## Users

1. **Everyday photo cleaner (primary):** At home on a Mac or Windows laptop, often with an external USB drive plugged in. Job: clear exact copies and smaller WhatsApp-recompressed duplicates without risking family photos or using a terminal.
2. **Returning CLI user (secondary):** At a desk running `photodedupe ui` on an existing scan. Job: visually inspect near-duplicate groups (where CSV paths aren't enough) and quarantine approved extras cleanly.

## Voice and writing style

- **Tone:** Calm, plain, and reassuring. Never alarmist, pushy, or technical.
- **Words to use:** Keep, Move to quarantine, Undo, Original, Smaller copy, Read-only scan, Nothing deleted.
- **Words to avoid:** Delete, Purge, SHA-256, pHash, Hamming distance, SQLite, EXIF tags. Translate signals into plain cues (*"Has camera date"*, *"4.2 MB vs 180 KB"*, *"WhatsApp folder"*, *"Named folder"*).
- **Errors:** Always say what happened, why, and what to do next.
- **Length:** Short one-line labels and everyday English. Always state plainly: *"Near-duplicate matching covers photos; videos are matched byte-for-byte."*

Sample lines:
- **Success:** *"Moved 48 copies to `_duplicates_review` (1.8 GB freed). Nothing was deleted — click Undo anytime to put them back."*
- **Empty state:** *"No duplicates found in these folders. Your photos were never changed."*
- **Error:** *"Couldn't reach `F:\Backup` because the drive was disconnected. Plug it back in and click Resume — your progress is saved."*

## Key flows

### 1. Scan 1 folder or 2 drives
1. Open the app (double-click Mac/Windows download or run `photodedupe ui`).
2. Pick 1 photo folder (or 2 folders/drives) and click **Start read-only scan**.
3. Watch live 4-stage progress (finding photos & videos, checking exact copies, reading photo dates, spotting smaller & similar copies); pause or unplug anytime and click **Resume** later.
4. Land on the review summary showing duplicate groups found and space that can be freed.

### 2. Visually review and adjust
1. Filter groups by All, Exact copies, or Smaller & similar copies (sorted largest space savings first).
2. Review one group at a time on a large side-by-side stage (including `.heic` thumbnails) with plain keeper cues.
3. Click **Keep this instead** to swap what stays, or **Skip group** to leave all copies untouched.
4. Optionally use bulk actions: **Approve exact copies**, or for smaller & similar copies pick **one of only two buttons** — **Keep all originals · Recommended** or **Keep all smaller / compressed copies**. Clicking either opens a **double-confirmation modal** showing side-by-side what stays in your folders and what moves to `_duplicates_review`.

### 3. Quarantine and undo
1. Click **Review quarantine plan** to see exact copy count, space to free, `_duplicates_review` destination, and the same two-option confirmation for smaller & similar photos (with double confirmation on change).
2. Click **Move to quarantine** — only approved extras move, every group keeps at least one copy, and nothing is deleted.
3. See confirmation with **Open quarantine folder** and one-click **Undo last move** to restore files to their exact original paths.

## Chosen mock

- **Chosen wireframe layout:** [wireframe-a.html](../design/wireframe-a.html) — Linear 4-step Guided Wizard + Focus Card review, chosen for low clutter and calm focus for non-techies, updated with the 2-button smaller & similar bulk choice and double-confirmation modal.
- **Alternative wireframe:** [wireframe-b.html](../design/wireframe-b.html) — Master-Detail Split Workspace (rejected as busier for first-time everyday users).
- **Chosen visual direction:** [hifi-b.html](../design/hifi-b.html) — **Look B: Crisp Studio Lightbox**, chosen over Look A (Look A felt too "AI sloppy") for its clean native desktop photo-utility feel and dark photo mats that make image quality differences easy to judge.
- **Alternative visual direction:** [hifi-a.html](../design/hifi-a.html) — Warm Paper & Editorial Archive (rejected).

## Style sheet (Look B — Crisp Studio Lightbox)

- **Colours:**
  - Page canvas: `#F3F5F8` (cool slate tint)
  - Card surface: `#FFFFFF`
  - Hairline borders: `#DCE2EA` (strong divider `#CBD5E1`)
  - Primary text: `#0F172A`
  - Secondary text: `#526071`
  - Primary action / active step: `#2563EB` (hover `#1D4ED8`, soft tint `#EFF6FF`)
  - Keep badge: `#0F766E` text on `#ECFDF5` with `#99F6E4` border
  - Quarantine badge: `#B45309` text on `#FFFBEB` with `#FDE68A` border (calm amber, never alarming red)
  - Photo mat / lightbox frame: `#111827` (dark charcoal so thumbnails pop)
- **Typography:**
  - UI & headings: `-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif` (tight `-0.02em` tracking on headings)
  - File paths: `ui-monospace, SFMono-Regular, Menlo, Consolas, monospace`
  - Numbers & file sizes: `font-variant-numeric: tabular-nums`
- **Spacing:** Clean, structured layout (`max-width: 1040px`, `24px` section padding, `16px` card padding, `16px` grid gap).
- **Corners & elevation:** Crisp `8px` card radius, `6px` button radius, pill filter chips (`999px`), `1px` crisp borders with minimal subtle shadow (`0 1px 2px rgba(15, 23, 42, 0.04)`).
