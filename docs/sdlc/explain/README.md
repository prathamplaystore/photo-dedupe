Feature: local-web-ui

Plan diagrams for `local-web-ui` (renders on GitHub and in VS Code's Markdown preview):

- [plan-components.md](plan-components.md) — Maps all offline components (browser UI, local Python server, runner, thumbnailer, quarantine mover, SQLite DB) and highlights that Settings re-grouping should share the runner's single DB write lock and bound the thumbnail cache.
- [plan-sequence.md](plan-sequence.md) — Traces the main user journey from picking folders and read-only scanning through visual review, Settings re-grouping, 2-button double confirmation, quarantine, and undo.
- [plan-erd.md](plan-erd.md) — Shows all 7 SQLite schema v2 tables (`files`, `report`, `scan_roots`, `app_settings`, `group_decisions`, `quarantine_batches`, `quarantine_moves`), highlighting `group_decisions` keyed by `group_key` and noting secondary indexes to add on `report(group_key)` and `quarantine_moves(batch_id)`.
