# photodedupe

Finds exact and near-duplicate photos and videos across drives and writes a review report.
It never deletes or moves anything. Public repo, MIT. `dedupe_spec.md` is the design spec.

## Commands

- Set up: `python -m venv .venv` then `.venv\Scripts\pip install -e ".[dev]"`
- Test: `.venv/Scripts/python.exe -m pytest -q` (33 tests, a few seconds)
- Lint and format: `.venv/Scripts/ruff.exe check .` and `.venv/Scripts/ruff.exe format .`
  (a hook runs both on every edited .py file)
- Check it all: `/verify`
- Pipeline, in order, each step resumable: `scan` → `hash` → `metadata` → `phash` → `report`
  (`photodedupe --help`; `apply` is registered but not built yet)

## How it works

- SQLite (`dedupe.sqlite`) is the source of truth: one `files` table, rows move through
  `scanned → hashed → exif_done → phash_done`. Every phase resumes by querying for rows not
  yet at its status. File identity is path + size + mtime.
- Full SHA-256 only for files that share size and a quick hash (first and last 64 KB).
- Near duplicates compare perceptual hashes only within time or size buckets, never all pairs.
- Keep rule, in priority order: has EXIF > bigger file > not in a WhatsApp / Telegram /
  Downloads / Cache / .thumbnails folder > earlier mtime.

## Rules

- Read-only up to and including `report`. A future `apply` may only move files into
  `_duplicates_review/` and log every move; never delete.
- Every file appears in exactly one report row, and every duplicate set keeps at least one copy.
- Wrap file reads so a corrupt file is logged and skipped, never crashes a multi-hour run.
- Batch SQLite writes; never hold all rows in memory.

## Mistakes to avoid

- A set where every copy was marked for removal once slipped through (321 sets in a real
  report). Any change to grouping or the keep rule needs a test that each set keeps one file.
- Pillow, pillow-heif, imagehash and exifread are required dependencies, not extras: a plain
  `pip install` from GitHub must work.
- The user's own databases, CSVs, `.out` and `.pkl` files sit in this folder and hold real
  file names and paths. They're gitignored; never commit, quote or upload them. Don't invent
  numbers from them either: read the real report.
- This repo is public: no real paths, names or emails in code, tests or docs.
- Commit as `prathamplaystore <270572423+prathamplaystore@users.noreply.github.com>`.

New rules get here only with the user's OK: propose each as `You: confirm CLAUDE.md rule: ...`
in `TODOS.md` and ask. On yes, add it here and remove the to-do; on no, just remove it.
`TODOS.md` is gitignored in this public repo, so it stays local.
