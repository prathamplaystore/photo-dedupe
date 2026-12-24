# Contributing to photodedupe

Thanks for wanting to help. Ideas, bug reports and pull requests are all welcome.

## Ground rules

1. **Never delete, never surprise.** Scanning stays read-only. Anything that touches
   files must be a separate, explicit step that moves (never deletes) and logs every
   move so it can be undone. PRs that break this won't be merged, however handy.
2. **Resumable and idempotent.** Every step should survive being interrupted and rerun.
   SQLite is the source of truth; don't hold the whole collection in memory.
3. **No personal data in the repo.** Never commit databases, logs, reports or real file
   paths. Use the temporary-folder fixtures in `tests/` for test data.

## Getting set up

```bash
git clone https://github.com/prathamplaystore-svg/photo-dedupe
cd photo-dedupe
python -m venv .venv
.venv/bin/pip install -e ".[dev]"      # Windows: .venv\Scripts\pip ...
.venv/bin/python -m pytest
```

## Making a change

- For anything bigger than a small fix, open an issue first so we can agree on the
  approach.
- Keep PRs focused on one thing, and add or update tests for what you change.
- If you change behaviour, update the README, and [dedupe_spec.md](dedupe_spec.md) if
  the design changes.
- Say in the PR which OS you tested on.

## Reporting a bug

Include your OS, Python version, the command you ran and the error. A few lines from the
`.log` file next to your database help a lot, but remove any file paths you'd rather
not share.
