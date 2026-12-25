---
description: Lint, format-check and test photodedupe, then run the pipeline on a tiny sample
---

Check that the current state of photodedupe works. Run each step even if an earlier one fails,
then report a short pass/fail table and the exact failing output for anything that failed.

1. Lint: `.venv/Scripts/ruff.exe check .`
2. Format: `.venv/Scripts/ruff.exe format --check .`
3. Tests: `.venv/Scripts/python.exe -m pytest -q`
4. End to end on throwaway data, in a new temp folder outside the repo:
   - make a few images with Pillow: two byte-identical copies, one resized copy of the same
     picture and one unrelated picture
   - run `scan --drive-a <temp>/photos`, `hash`, `metadata`, `phash` and `report --out <temp>/r.csv`,
     all with `--db <temp>/t.sqlite`
   - confirm the report has one exact set and one near set, every file appears in exactly
     one row, and each set keeps at least one file
   - delete the temp folder

Never point this at the user's real drives or at the `.sqlite` / `.csv` files in the repo
folder. This command only reports; don't fix anything unless asked.
