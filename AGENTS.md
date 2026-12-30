# AGENTS.md

This project's instructions for AI coding agents are in [CLAUDE.md](CLAUDE.md): read it first
and follow it. Workflow steps live in `.claude/skills/<step>/SKILL.md`; if your tool has no
slash commands, the user can ask for a step by name and you follow that file. In Codex and
Antigravity they may also be copied to `.agents/skills/` (run as `$scope` or `/scope`).

## Voice

- Calm, plain, and reassuring — short one-line labels in everyday English.
- Use: Keep, Move to quarantine, Undo, Original, Smaller copy, Read-only scan, Nothing deleted.
- Avoid: Delete, Purge, SHA-256, pHash, Hamming distance, SQLite, EXIF tags (use plain cues like "Has camera date", "4.2 MB vs 180 KB", "WhatsApp folder").
- Errors always state what happened, why, and what to do next.
- State plainly in UI copy: "Near-duplicate matching covers photos; videos are matched byte-for-byte."
