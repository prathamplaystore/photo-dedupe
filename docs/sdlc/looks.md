Feature: local-web-ui
Verdict: PASS
Checked: photodedupe/ui_assets/{index.html,styles.css,app.js} against docs/sdlc/design.md (Look B) + multi-folder Step 1 & live-demo polish
Visual direction: Look B — Crisp Studio Lightbox (cool slate canvas, cobalt actions, dark #111827 mats)
Baselines: tests/looks/ does not exist (CLAUDE.md lists CLI/library; no Playwright suite or baseline PNGs)
Blocking findings: None
Next stage: /check aggregation

## Summary

Fresh independent visual and design-conformance inspection of `photodedupe/ui_assets/index.html`, `photodedupe/ui_assets/styles.css`, and `photodedupe/ui_assets/app.js` against `docs/sdlc/design.md` (Look B — Crisp Studio Lightbox). All Look B color tokens (WCAG AA contrast verified), dark `#111827` photo mats, calm plain-English voice rules, zero external URLs, dynamic multi-folder Step 1 list (`+ Add another folder or drive`, single/multi-column grid), `.btn-soft-primary` on `Approve & next →`, `Finalize →` sticky CTA, persistent `#last-batch-banner` Undo card, and `#modal-manual-note` pass with zero blocking findings.

## Baseline screenshot status (`tests/looks/`)

- `tests/looks/` does **not** exist in the repository (`CLAUDE.md` specifies `Project type: CLI / library` with no Playwright suite or committed baseline PNGs).
- No baseline PNGs were generated or modified in this run. Visual, layout, contrast, responsive-grid, copy, and DOM/CSS/JS integrity checks were completed by full static inspection of `index.html`, `styles.css`, and `app.js`.
- Optional future enhancement: add Playwright `toHaveScreenshot()` specs in `tests/looks/` at `1280x800` and `375x812` (`maxDiffPixelRatio: 0.01`, `animations: 'disabled'`).

## Key UI & polish verification

| Item | Verification | Status |
| --- | --- | --- |
| Multi-folder Step 1 list (`+ Add another folder or drive`, single/multi-column layout) | `#folder-list` (`index.html:60`) renders dynamic `.folder-card` items (`app.js:207-270,965`) with `#add-folder-btn` (`+ Add another folder or drive`, `index.html:63`, wired at `app.js:956-961`, disabled at `MAX_FOLDERS = 10`). `.folder-grid` (`styles.css:432-441`) switches cleanly between `.single` (`minmax(0, 680px)` for 1 folder — shrinks gracefully without overflow on mobile) and 2-column `repeat(2, minmax(0, 1fr))` (`16px` gap) for 2–10 folders, collapsing to `1fr` at `max-width: 780px` (`styles.css:1453-1464`). Each card includes accessible `<label class="sr-only">`, monospace `.path-input`, `Choose folder…`, and conditional `Remove` when `> 1` folder. | PASS |
| `.btn-soft-primary` on `Approve & next →` | `#footer-next-btn` (`index.html:219`) uses `btn btn-soft-primary btn-sm`; `.btn-soft-primary` (`styles.css:306-316`) applies `--primary-tint` (`#EFF6FF`) fill with `--primary` (`#2563EB`) border/text (`4.75:1` AA contrast) and `#DBEAFE` / `--primary-hover` (`#1D4ED8`, `5.49:1` AA) hover. `app.js:529-530` toggles text to `Approve & finalize →` on the last group so the sticky `Finalize →` button remains the sole solid cobalt primary CTA on Step 3. | PASS |
| `Finalize →` CTA | `#go-quarantine-plan-btn` (`index.html:338`) in `#sticky-bar` reads `Finalize →` with solid `.btn-primary` (`#2563EB`, `5.17:1` AA contrast) and is enabled once at least 1 copy is approved (`app.js:157`). Stepper Step 4 (`index.html:40`) and Step 4 heading (`index.html:247`) align consistently on `Finalize`. | PASS |
| Persistent Undo banner (`#last-batch-banner`) | `#last-batch-banner` (`index.html:233-243`, styled via `.last-batch-card` in `styles.css:1207-1223` with `#EFF6FF` fill, `#BFDBFE` border, `16.40:1` title / `5.90:1` subtitle AA contrast) hydrates `state.activeUndoBatch` from `GET /api/state` (`data.last_batch`, `app.js:191-196`) and renders whenever an undone-eligible batch exists on the Step 4 plan view (`app.js:725-737`), with `Open quarantine folder` and `Undo last move` wired to `batch_id` (`app.js:1030-1035`). Step 4 contains no redundant confirmation radio cards. | PASS |
| `#modal-manual-note` in double-confirmation modal | `#modal-manual-note` (`index.html:359`) sits cleanly between `.modal-split` and `.modal-actions` inside `#confirm-modal` with `.muted-sub.hidden` (`#526071` on `#FFFFFF`, `6.42:1` AA contrast, `14px` bottom margin). `app.js:668-676` populates plain reassuring copy (`"Your N hand-picked group(s) stay(s) untouched."`) via `textContent` when `preview.manual_preserved > 0` and hides it otherwise. | PASS |

## Look B design conformance checklist

| Area | Requirement (`docs/sdlc/design.md`) | Implementation check | Status |
| --- | --- | --- | --- |
| Look B palette & contrast | Canvas `#F3F5F8`, surface `#FFFFFF`, borders `#DCE2EA`/`#CBD5E1`, text `#0F172A`/`#526071`, primary `#2563EB`/`#1D4ED8`/`#EFF6FF`, Keep `#0F766E`/`#ECFDF5`/`#99F6E4`, Quarantine `#B45309`/`#FFFBEB`/`#FDE68A` (calm amber, never alarming red) | All exact tokens in `styles.css:4-20`; full hex scan across `index.html` (4 hexes), `styles.css` (22 hexes), and `app.js` (0 hexes) confirms zero alarming red colors; all 11 foreground/background text pairs pass WCAG AA (`4.75:1`–`17.85:1`). | PASS |
| Dark photo mats | `#111827` lightbox frame so thumbnails pop | `--photo-mat: #111827` (`styles.css:20`); `.photo-mat` (`styles.css:878-908`) uses 4:3 `#111827` frame, `object-fit: contain`, and high-contrast `.mat-size-pill` (`17.06:1`). | PASS |
| Typography & numbers | System sans (`-0.02em` headings), monospace paths, `tabular-nums` for numbers & sizes | `--font-sans` & `--font-mono` (`styles.css:24-25`), `-0.02em` headings, `font-variant-numeric: tabular-nums` across step numbers, progress status, filter pills, group counter, file sizes, sticky bar, stat cards, and plan table. | PASS |
| Spacing, corners & elevation | `max-width: 1040px`, `24px` section padding, `16px` card padding & grid gap, `8px` card / `6px` button / `999px` pill radii, `0 1px 2px rgba(15, 23, 42, 0.04)` | `.app-wrap` `1040px` (`styles.css:59-63`), `.screen` `24px` (`styles.css:196-200`), `16px` gaps (`styles.css:432-437,806-810`), `--radius-card: 8px`, `--radius-btn: 6px`, pill chips `999px`, `--shadow-subtle` (`styles.css:21-23`). | PASS |
| 4-step Guided Wizard + Focus Card | Linear stepper (1 Pick folders → 2 Scan → 3 Review → 4 Finalize), one-group-at-a-time focus card, swap/skip, sticky bar, quarantine & undo states | All 4 screens (`index.html:54-328`), 4-stage progress (`index.html:109-138`), keeper-first `.compare-grid` (`app.js:560-613`), `#sticky-bar` (`index.html:332-340`), done & undone confirmation views (`index.html:298-328`). | PASS |
| 2-button Smaller & Similar bulk + double-confirmation modal | Exactly 2 choices (`Keep all originals · Recommended` / `Keep all smaller / compressed copies`) opening side-by-side kept vs. quarantined confirmation modal | Both buttons (`index.html:190-191`) trigger `openSimilarConfirmModal` (`app.js:638-680,1007-1009`) populating `#confirm-modal` (`.modal-split` `.keep-box` vs `.quarantine-box`, `index.html:343-365`) plus `#modal-manual-note`. | PASS |
| Tucked-away Settings drawer | Header `Settings` trigger, 3 plain-language knobs + read-only keep-rule list | `#open-settings-btn` (`index.html:46`) opens `#settings-drawer` (`index.html:368-431`) with `Photo similarity`, `Drive speed`, `Smaller & similar photo matching`, and 5-item read-only keep order. | PASS |
| Calm voice & required disclosures | Reassuring plain English, no jargon in main flows, photo-vs-video disclosure | Zero `SHA-256`, `pHash`, `Hamming`, `SQLite`, `EXIF`, or destructive `Delete`/`Purge` in Steps 1–4 or `#confirm-modal` (`deleted` appears only in reassuring "Nothing deleted" / "Nothing is deleted" / "Nothing was deleted"); *"Near-duplicate matching covers photos; videos are matched byte-for-byte."* present on Steps 1, 2, 3, and 4 (`index.html:86,148,225,311`). | PASS |
| Zero external URLs (100% offline) | No `http://`, `https://`, CDN, `@import`, or external `url()` references | Regex scan across `index.html`, `styles.css`, and `app.js` confirms 0 external URLs; only relative `/assets/*` and `/api/*` paths, inline SVG brand mark, and system fonts. | PASS |
| DOM/CSS/JS integrity | Every JS DOM lookup and selector resolves cleanly | All 86 unique `$("...")` lookups in `app.js` resolve against the 96 IDs in `index.html` (`0` missing); all `querySelector`/`querySelectorAll` selectors match HTML or dynamically rendered elements cleanly. | PASS |

## Non-blocking observations

1. **Unused leftover CSS/JS from replaced controls (`photodedupe/ui_assets/styles.css:363-430,1092-1115,1457,1461`; `photodedupe/ui_assets/app.js:42,702-703`):** `.mode-switch` / `.mode-card` / `.radio-dot` / `.mode-title` / `.mode-desc` (from the old 1-vs-2 folder toggle), `.pref-confirm-box` / `.pref-choice-grid` (from removed Step 4 radio cards), and the `source === "quarantine"` branch in `confirmSimilarBulk` are dead code/styles. Harmless, easy cleanup later.
2. **Inline spacing style on `#modal-manual-note` (`photodedupe/ui_assets/index.html:359`):** Uses `style="margin-bottom: 14px;"` instead of a CSS class in `styles.css`. Visually clean and non-blocking.
3. **Narrow mobile wrapping (`photodedupe/ui_assets/styles.css:70,453-458,1134-1163`):** At `375px` width, `.plan-table` has 4 columns without an `overflow-x: auto` wrapper inside `.app-shell` (`overflow: hidden`), and `.folder-card-head` does not set `flex-wrap: wrap` (though `.folder-label` wraps gracefully without overflowing). Low impact for desktop Mac/Windows users.
4. **Technical footnotes in tucked-away Settings drawer (`photodedupe/ui_assets/index.html:387,413`):** `#settings-drawer` mentions `"perceptual hash Hamming distance"` and `"EXIF metadata"` in optional explainer notes while keeping the main 4-step wizard completely jargon-free.

## Blocking findings

None.
