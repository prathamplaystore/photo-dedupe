Feature: local-web-ui
Stage: Security Audit (OWASP / STRIDE) — Re-check after commit 1483d12
Verdict: PASS
Blocking findings: 0 (0 Critical, 0 High, 0 Medium)
Non-blocking findings: 5 Low, 3 Informational
Scope: Commit `1483d12` (`photodedupe/quarantine.py`, `photodedupe/ui_server.py`, `photodedupe/ui_assets/*`) and full branch security posture
Next stage: /ship (pending /review and /qa)

## Verdict

**PASS** — No Critical, High, or Medium exploitable vulnerabilities were found in commit `1483d12` or the existing local Web UI security controls. `renderFolderList()` properly escapes all dynamic path values in double-quoted HTML attributes, `'moving'` undo crash recovery resists path/size spoofing from HTTP clients and prior-batch collisions while failing closed on conflicts, and all localhost binding, `Host` header, and session-token/CSRF guards remain intact. Five Low-severity hardening opportunities and three Informational notes remain non-blocking.

## Commit `1483d12` Delta Audit

- **XSS audit of `renderFolderList()` and UI asset changes (`photodedupe/ui_assets/app.js`, `index.html`, `styles.css`):**
  - `renderFolderList()` (`app.js:209-270`): Builds folder cards with `card.innerHTML` (`app.js:233-244`). All dynamic folder path values (`pathVal`, sourced from SQLite `scan_roots`, user input, or `/api/pick-folder`) and `placeholder` strings are passed through `escapeHtml()` inside double-quoted attributes (`value="${escapeHtml(pathVal)}"`, `placeholder="${escapeHtml(placeholder)}"`). `idx` is a numeric array index, `subtitle` is selected from three static string literals, and `removeBtn` is a static HTML snippet interpolating numeric `idx`. All event handlers (`input`, `click`) are bound via `addEventListener`, with zero inline event attributes.
  - `#modal-manual-note` (`app.js:668-676`, `index.html:359`): Uses `.textContent` with integer `preview.manual_preserved` — no HTML sink.
  - `#last-batch-banner` (`app.js:711-721`): Both `#last-batch-title` and `#last-batch-sub` continue to use `.textContent`, neutralizing any HTML metacharacters in `quarantine_root`.
  - Full DOM sink scan across `photodedupe/ui_assets/*`: Verified all 15 `.innerHTML` sites (`app.js:212,233,492,501,504,507,566,587,655,657,662,664,759,810,827`); every user/filesystem/error string is escaped via `escapeHtml()` inside double-quoted attributes or text nodes, and all remaining interpolations are server integers or `formatBytes()`. Zero `outerHTML`, `insertAdjacentHTML`, `document.write`, `eval`, `new Function`, `javascript:`, or external `http(s)://` URLs exist in `photodedupe/ui_assets/*`.
- **Path & size spoofing audit of `'moving'` undo recovery (`photodedupe/quarantine.py:220-228, 924-958, 1072-1267`):**
  - **No client-supplied paths or sizes:** `POST /api/quarantine/undo` (`ui_server.py:1182-1208`) accepts only an optional integer `batch_id` (explicitly rejecting `bool`). `source_path`, `dest_path`, and `size_bytes` are read strictly from the local SQLite `quarantine_moves` table written by `apply_quarantine()`.
  - **Pre-move collision resolution (`_pick_free_dest`, `quarantine.py:220-228, 926-937`):** `planned_dest` is derived from `_quarantine_dest()` (constrained under `<source_root>/_duplicates_review/`) and resolved to a non-existent `stem (n).ext` path before committing the write-ahead `'moving'` row, preventing a crash mid-move from associating a new move with a pre-existing quarantined file from an earlier batch. `_move_without_overwrite()` still enforces `O_CREAT | O_EXCL` / `os.link` no-overwrite semantics.
  - **Fail-closed crash states (`undo_batch`, `quarantine.py:1094-1168`):**
    - Crash before move (`src_exists and not dst_exists`): marks row `'undone'` without touching disk.
    - Crash mid-copy or between `os.link` and `os.unlink` (`src_exists and dst_exists`): falls through to `if os.path.lexists(source_path):`, marks `'undo_conflict'`, and leaves both files untouched without overwriting `source_path`.
    - Crash after unlink before SQLite `'moved'` update (`dst_exists and not src_exists`): checks `actual_size == size_bytes` (when `size_bytes > 0`) and flags `'undo_conflict'` on mismatch; restores only via `_move_without_overwrite(..., allow_rename=False)`, guaranteeing zero overwrites.
    - Minor hardening gap noted in Low #5 (`size_bytes == 0` bypasses the size check, and `undo_batch` does not assert `dest_path` is a non-symlink inside `_duplicates_review`).
- **Localhost, `Host` header, and session-token guards (`photodedupe/ui_server.py`):**
  - `create_server()` (`ui_server.py:1353-1379`): Strictly rejects any `host != "127.0.0.1"` with `ValueError` and binds `("127.0.0.1", port)`.
  - `_check_host()` (`ui_server.py:336-340`): Exact match on `{127.0.0.1:<port>, localhost:<port>}`, enforced first in both `do_GET()` (`ui_server.py:426`) and `do_POST()` (`ui_server.py:797`).
  - Session token & CSRF (`ui_server.py:342-370, 442-484, 808-810, 1369`): 256-bit `secrets.token_urlsafe(32)` compared via `hmac.compare_digest()`; `HttpOnly; SameSite=Strict; Path=/` cookie set only on validated `GET /?token=...`; `<meta name="photodedupe-token">` injected only when authenticated; `GET /api/*` requires cookie or `X-Session-Token` (no CORS headers); `POST /api/*` strictly requires `X-Session-Token` header (cookie alone rejected with `403`).
  - SQL & busy-lock integrity (`ui_server.py:227-285, 580-609, 1166-1208`): New `_api_get_state()` `last_batch` join and `_compute_similar_bulk()` manual-keeper preservation query use static/parameterized SQL with no user-controlled interpolation; `POST /api/quarantine/apply` and `POST /api/quarantine/undo` remain serialized under `runner.write_lock` and blocked whenever `runner.is_busy()`.

## Findings

### Low

1. **Session token logged in plaintext under `-v` / `--verbose`**
   - **Location:** `photodedupe/ui_server.py:331-332`, `photodedupe/logconfig.py:34`
   - **STRIDE / OWASP:** Information Disclosure / A09 (Security Logging and Monitoring Failures)
   - **Details:** `BaseHTTPRequestHandler.log_request()` passes `self.requestline` (including `GET /?token=<SESSION_TOKEN> HTTP/1.1` on initial browser launch) to `_UIRequestHandler.log_message()`, which emits it at `DEBUG` level. With `photodedupe -v ui`, `logconfig.py:34` lowers the file handler to `DEBUG`, writing the active token into `<db>.log`.
   - **Impact:** Local users with read access to the log file while the ephemeral server is running, only when `-v` is explicitly passed.
   - **Suggested fix:** Redact `token=...` query parameters in `_UIRequestHandler.log_message()` before logging.

2. **Missing defense-in-depth browser security headers (`CSP`, `X-Frame-Options`, `Referrer-Policy`)**
   - **Location:** `photodedupe/ui_server.py:374-389`, `photodedupe/ui_server.py:451-484`
   - **STRIDE / OWASP:** Tampering / Elevation of Privilege / A05 (Security Misconfiguration)
   - **Details:** Responses emit `X-Content-Type-Options: nosniff` and `Cache-Control: no-store` on JSON and `/`, but omit `Content-Security-Policy`, `X-Frame-Options: DENY`, and `Referrer-Policy: no-referrer`. Because authenticated `GET /` embeds the session token in `<meta name="photodedupe-token">`, a strict CSP would contain any future DOM XSS regression.
   - **Impact:** Not currently exploitable (`SameSite=Strict` blocks authenticated cross-site framing, no XSS exists, and no external resources exist in `ui_assets/`).
   - **Suggested fix:** Add `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, and `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'` to `_handle_index()` (and `X-Frame-Options`/`Referrer-Policy` in `_send_bytes()`).

3. **Symlink & Python 3.11 Windows junction hardening in inventory and quarantine**
   - **Location:** `photodedupe/inventory.py:53,139,207`, `photodedupe/quarantine.py:714,736,767,832,1099,1170`
   - **STRIDE / OWASP:** Tampering / A01 (Broken Access Control)
   - **Details:**
     - `inventory.py:53` falls back to `lambda _path: False` when `os.path.isjunction` is absent (Python 3.11 on Windows, while `pyproject.toml` declares `>=3.11`), so NTFS junctions would not be skipped on Python 3.11.
     - `inventory.py:139,207` uses `os.path.abspath` instead of `os.path.realpath`, so scanning both a directory and a symlink to it can create duplicate DB rows.
     - `quarantine.py:714,736,767,832,1099,1170` uses `os.path.isfile()` / `os.stat()` (following symlinks) without rejecting `os.path.islink()` on a symlink planted between scan/crash and apply/undo or supplied via `--report FILE.csv`.
   - **Impact:** Requires local write access between scan/crash and apply/undo, a crafted `--report` CSV, or Python 3.11 on Windows with NTFS junctions. Existing no-overwrite (`os.link` / `O_CREAT | O_EXCL`) and `os.path.samefile()` guards prevent destination overwrites and keeper loss.
   - **Suggested fix:** Canonicalize scan roots with `os.path.realpath`, detect Windows junctions on Python 3.11 via `os.lstat(p).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT`, and explicitly reject `os.path.islink()` on source, keeper, and undo `dest_path`.

4. **Overly broad workflow permissions and unpinned release build tooling**
   - **Location:** `.github/workflows/release.yml:9-10,27,63`, `.github/workflows/ci.yml:1-27`
   - **STRIDE / OWASP:** Elevation of Privilege / A08 (Software and Data Integrity Failures)
   - **Details:** `release.yml` grants top-level `permissions: contents: write` to both `build` and `release` jobs; `ci.yml` lacks explicit `permissions: contents: read`; `release.yml:27` installs unpinned `pyinstaller`; third-party actions (`softprops/action-gh-release@v2`) use mutable tags rather than commit SHAs.
   - **Impact:** Enlarges CI/CD supply-chain blast radius if a dependency or tag were compromised.
   - **Suggested fix:** Set top-level `permissions: contents: read` in both workflows, scope `contents: write` only to the `release` job, pin `pyinstaller==<version>`, and pin actions to full commit SHAs.

5. **Edge-case hardening in `'moving'` undo recovery (`size_bytes == 0` and `_duplicates_review` containment)**
   - **Location:** `photodedupe/quarantine.py:1091,1117,1192`
   - **STRIDE / OWASP:** Tampering / Integrity (A04 Insecure Design)
   - **Details:**
     - `quarantine.py:1117` checks `if dst_exists and not src_exists and size_bytes > 0:`. If a 0-byte duplicate file was being moved (`m["size_bytes"] == 0`) or `size_bytes` was `NULL`, the size verification is skipped; if a concurrent non-empty file occupied `planned_dest` during the brief window between `_pick_free_dest()` and `_move_without_overwrite()` and the process crashed before the SQLite `UPDATE`, `undo_batch()` would move that unrelated file to `source_path`.
     - Unlike `_cleanup_empty_quarantine_dirs()` (`quarantine.py:1022`), `undo_batch()` does not assert `QUARANTINE_DIR_NAME in Path(os.path.abspath(dest_path)).parts` before moving `dest_path -> source_path`, which would provide defense-in-depth if a user ever opened an untrusted `.sqlite` file.
   - **Impact:** Not remotely exploitable; requires either a local race + mid-move crash on a 0-byte file or an attacker-controlled local SQLite database file. `_move_without_overwrite(..., allow_rename=False)` still prevents overwriting any existing file at `source_path`.
   - **Suggested fix:** Check `m["size_bytes"] is not None` (and reject `None` as `undo_conflict` for `'moving'` rows) so 0-byte rows verify `actual_size == 0`, and verify `QUARANTINE_DIR_NAME in Path(os.path.abspath(dest_path)).parts` and `not os.path.islink(dest_path)` before restoring in `undo_batch()`.

### Informational

1. **`escapeHtml()` omits single-quote escaping (`photodedupe/ui_assets/app.js:57-63`):** Escapes `&`, `<`, `>`, and `"`. Safe today because every HTML attribute in `app.js` (including `renderFolderList()`) is double-quoted, but adding `.replace(/'/g, "&#39;")` guards against future single-quoted attributes.
2. **Absolute-path invariant for OS folder opener & `ffprobe` (`photodedupe/ui_server.py:164-170`, `photodedupe/exif_extract.py:126-127`):** Both use list-form `subprocess` (`shell=False`) or `os.startfile` on paths expected to be absolute; asserting `os.path.isabs(target_dir)` in `_api_post_open_folder()` (`ui_server.py:1228-1273`) and passing `os.path.abspath(str(path))` to `ffprobe` hardens against leading-dash option injection on direct library calls.
3. **Ephemeral token in browser launch URL (`photodedupe/ui_server.py:1325,1330`):** Passing `/?token=<token>` to `webbrowser.open()` briefly exposes the token in process arguments on multi-user hosts; `app.js:12-17` immediately strips it via `history.replaceState`. Acceptable for a single-user local desktop utility.

## Audit Coverage Summary

| Area | Status | What was checked & why it is clean |
| --- | --- | --- |
| Localhost binding | Clean | `create_server()` (`ui_server.py:1353-1379`) raises `ValueError` for any host other than `127.0.0.1` and binds `("127.0.0.1", port)`. |
| DNS rebinding (`Host` header) | Clean | `_check_host()` (`ui_server.py:336-340`) enforces exact match on `{127.0.0.1:<port>, localhost:<port>}` on every `GET` and `POST`; other HTTP methods return `501`. |
| CSRF & cross-site read protection | Clean | 256-bit `secrets.token_urlsafe(32)` compared with `hmac.compare_digest()`. `GET /?token=...` sets `HttpOnly; SameSite=Strict; Path=/` cookie; unauthenticated `GET /` omits `<meta name="photodedupe-token">`. All `GET /api/*` require cookie or `X-Session-Token` (no CORS headers). All `POST /api/*` strictly require `X-Session-Token` (cookie alone returns `403`). |
| XSS / HTML injection (`app.js`, `renderFolderList`) | Clean | Audited `renderFolderList()` (`app.js:209-270`), `#modal-manual-note` (`app.js:668-676`, `.textContent`), `#last-batch-banner` (`app.js:711-721`, `.textContent`), and all 15 `.innerHTML` sites across `app.js`. Every dynamic path/filename/cue/warning string uses `escapeHtml()` inside double-quoted attributes or text nodes. |
| `'moving'` undo crash recovery | Clean (see Low #3, #5) | `POST /api/quarantine/undo` accepts integer `batch_id` only; `_pick_free_dest()` prevents pre-existing destination collision before logging `'moving'`; `undo_batch()` handles before-move, mid-move conflict (both exist), and post-move size verification (`actual_size != size_bytes` -> `undo_conflict`), and restores with `allow_rename=False` (never overwrites). |
| Path traversal & manifest safety | Clean | `/assets/*` (`ui_server.py:486-513`) rejects `/`, `\`, `..`, `\0` and checks `os.path.commonpath` after `.resolve()`. `/api/thumb/<id>` (`ui_server.py:768-792`) and `/api/open-folder` (`ui_server.py:1228-1273`) accept integer IDs only (rejecting `bool`) and resolve paths from SQLite. `_quarantine_dest()` (`quarantine.py:142-153`) checks `_is_strictly_under`. |
| Subprocess & SQL injection | Clean | All subprocess calls use list-form (`shell=False`) with timeouts; all SQL queries (including `_api_get_state()` `last_batch` join and `_compute_similar_bulk()`) are static or parameterized. |
| Concurrency & DoS limits | Clean | `runner.write_lock` + `runner.is_busy()` guard quarantine apply/undo; JSON body capped at 2 MiB (`ui_server.py:404-422`); UI caps folder additions at `MAX_FOLDERS = 10` (`app.js:207`). |
| Public repo hygiene | Clean | Zero secrets, tokens, private keys, personal paths, or external URLs/CDNs in `photodedupe/ui_assets/*` or commit `1483d12`. |
