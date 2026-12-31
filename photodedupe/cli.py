"""Command-line entry point.

Mirrors the CLI shape from the spec::

    photodedupe scan     --drive-a PATH --drive-b PATH --db dedupe.sqlite
    photodedupe hash     --db dedupe.sqlite --workers 6
    photodedupe metadata --db dedupe.sqlite --workers 6
    photodedupe phash    --db dedupe.sqlite --workers 6
    photodedupe report   --db dedupe.sqlite --out report.csv
    photodedupe apply    --db dedupe.sqlite [--exact-only | --report report.csv | --undo [BATCH_ID]]

Phases 1-6 are read-only against your photo folders. ``apply`` moves only
explicitly approved duplicates into ``<source_root>/_duplicates_review/`` and
supports one-command reversal via ``--undo``.
"""

from __future__ import annotations

import argparse
import csv
import sys

from . import (
    __version__,
    hashphase,
    inventory,
    metadataphase,
    phashphase,
    quarantine,
    reportphase,
    ui_server,
)
from .db import open_db
from .logconfig import setup_logging


def _add_db_arg(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--db",
        default="dedupe.sqlite",
        help="path to the SQLite database (default: dedupe.sqlite)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="photodedupe",
        description="Cross-drive photo/video duplicate finder (review-only).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="also print INFO-level logs to the console",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # --- scan (Phase 1: inventory) ---
    scan = sub.add_parser("scan", help="Phase 1: inventory files on the drives (read-only)")
    _add_db_arg(scan)
    scan.add_argument("--drive-a", metavar="PATH", help="root path of the first drive")
    scan.add_argument("--drive-b", metavar="PATH", help="root path of the second drive")
    scan.add_argument(
        "--label-a", default="drive_a", help="label stored for drive A (default: drive_a)"
    )
    scan.add_argument(
        "--label-b", default="drive_b", help="label stored for drive B (default: drive_b)"
    )
    scan.add_argument("--no-progress", action="store_true", help="disable the tqdm progress bar")
    scan.set_defaults(func=cmd_scan)

    # --- hash (Phase 2: exact-duplicate detection) ---
    h = sub.add_parser("hash", help="Phase 2: find exact duplicates by hashing (read-only)")
    _add_db_arg(h)
    h.add_argument(
        "--workers",
        type=int,
        default=hashphase.DEFAULT_WORKERS,
        help=f"parallel read workers (default: {hashphase.DEFAULT_WORKERS})",
    )
    h.add_argument(
        "--quick-only",
        action="store_true",
        help="stop after the fast 128KB quick-hash pass; skip full SHA-256",
    )
    h.add_argument(
        "--out",
        metavar="CSV",
        help="write the duplicate groups to this CSV file",
    )
    h.add_argument("--no-progress", action="store_true", help="disable the tqdm progress bar")
    h.set_defaults(func=cmd_hash)

    # --- metadata (Phase 3: EXIF / ffprobe) ---
    m = sub.add_parser("metadata", help="Phase 3: EXIF / ffprobe metadata extraction (read-only)")
    _add_db_arg(m)
    m.add_argument(
        "--workers",
        type=int,
        default=metadataphase.DEFAULT_WORKERS,
        help=f"parallel read workers (default: {metadataphase.DEFAULT_WORKERS})",
    )
    m.add_argument("--no-progress", action="store_true", help="disable the tqdm progress bar")
    m.set_defaults(func=cmd_metadata)

    # --- phash (Phase 4: perceptual near-duplicate hashing) ---
    ph = sub.add_parser("phash", help="Phase 4: perceptual near-duplicate hashing (read-only)")
    _add_db_arg(ph)
    ph.add_argument(
        "--workers",
        type=int,
        default=phashphase.DEFAULT_WORKERS,
        help=f"parallel read workers (default: {phashphase.DEFAULT_WORKERS})",
    )
    ph.add_argument(
        "--max-distance",
        type=int,
        default=None,
        help="max perceptual-hash Hamming distance for near duplicates (default: DB setting)",
    )
    ph.add_argument(
        "--out",
        metavar="CSV",
        help="write the near-duplicate groups to this CSV file",
    )
    ph.add_argument("--no-progress", action="store_true", help="disable the tqdm progress bar")
    ph.set_defaults(func=cmd_phash)

    # --- report (Phase 5+6: grouping, keep recommendation, review report) ---
    rp = sub.add_parser("report", help="Phase 5+6: write the duplicate-group review report")
    _add_db_arg(rp)
    rp.add_argument(
        "--max-distance",
        type=int,
        default=None,
        help="max perceptual-hash Hamming distance for near duplicates (default: DB setting)",
    )
    rp.add_argument(
        "--out",
        metavar="CSV",
        default="report.csv",
        help="write the report to this CSV file (default: report.csv)",
    )
    rp.set_defaults(func=cmd_report)

    # --- apply (Phase 7: reversible same-drive quarantine & undo) ---
    ap = sub.add_parser(
        "apply",
        help="Phase 7: move approved duplicates to _duplicates_review/ (reversible with --undo)",
    )
    _add_db_arg(ap)
    ap.add_argument(
        "--exact-only",
        action="store_true",
        help="move exact byte-identical duplicates only (leaves near-duplicate groups untouched)",
    )
    ap.add_argument(
        "--report",
        metavar="CSV",
        help="move extras listed in a hand-reviewed CSV report",
    )
    ap.add_argument(
        "--undo",
        nargs="?",
        type=int,
        const=-1,
        default=None,
        metavar="BATCH_ID",
        help="restore files from the latest quarantine batch (or a specific BATCH_ID)",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="print what would move without touching any files",
    )
    ap.set_defaults(func=cmd_apply)

    # --- ui (local browser UI + API server) ---
    ui = sub.add_parser("ui", help="launch the local web UI in your browser")
    _add_db_arg(ui)
    ui.add_argument(
        "--port",
        type=int,
        default=0,
        help="port on 127.0.0.1 to bind (default: 0 for auto)",
    )
    ui.add_argument(
        "--no-browser",
        action="store_true",
        help="do not automatically open the web browser",
    )
    ui.add_argument(
        "--pick-folder",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    ui.set_defaults(func=cmd_ui)

    return parser


def cmd_scan(args: argparse.Namespace) -> int:
    drives: list[tuple[str, str]] = []
    if args.drive_a:
        drives.append((args.label_a, args.drive_a))
    if args.drive_b:
        drives.append((args.label_b, args.drive_b))
    if not drives:
        print("error: provide at least one of --drive-a / --drive-b", file=sys.stderr)
        return 2

    log_path = setup_logging(args.db, verbose=args.verbose)
    conn = open_db(args.db)
    try:
        stats = inventory.run(conn, drives, show_progress=not args.no_progress)
    finally:
        conn.close()

    print(f"\nInventory complete. Log: {log_path}")
    for label, count in sorted(stats.per_drive.items()):
        print(f"  {label:<12} {count:>8} media files")
    print(f"  {'total':<12} {stats.seen:>8} media files")
    if stats.dir_errors or stats.file_errors:
        print(
            f"  skipped {stats.dir_errors} unreadable dir(s), "
            f"{stats.file_errors} unreadable file(s) — see log"
        )
    return 0


def _fmt_bytes(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024
    return f"{n:.1f} TB"


def _write_groups_csv(groups: list[dict], out_path: str) -> None:
    with open(out_path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(
            [
                "group",
                "match_type",
                "count",
                "size_bytes",
                "wasted_bytes",
                "min_distance",
                "max_distance",
                "cross_drive",
                "drives",
                "paths",
            ]
        )
        for i, g in enumerate(groups, 1):
            w.writerow(
                [
                    i,
                    g["match_type"],
                    g["count"],
                    g["size_bytes"],
                    g["wasted_bytes"],
                    g.get("min_distance", ""),
                    g.get("max_distance", ""),
                    g["cross_drive"],
                    "; ".join(sorted(set(g["drives"]))),
                    " | ".join(g["paths"]),
                ]
            )


def cmd_hash(args: argparse.Namespace) -> int:
    log_path = setup_logging(args.db, verbose=args.verbose)
    conn = open_db(args.db)
    try:
        stats = hashphase.run(
            conn,
            workers=args.workers,
            quick_only=args.quick_only,
            show_progress=not args.no_progress,
        )
        # In quick-only mode there is no full_hash yet, so report the
        # size+quick_hash "candidate" groups; otherwise the exact ones.
        exact = not args.quick_only
        groups = hashphase.duplicate_groups(conn, exact=exact)
        summary = hashphase.summarize(groups)
        if args.out:
            _write_groups_csv(groups, args.out)
    finally:
        conn.close()

    kind = "exact (SHA-256)" if not args.quick_only else "candidate (size + quick-hash)"
    print(f"\nHashing complete. Log: {log_path}")
    print(f"  quick-hashed:  {stats.quick_hashed}")
    if not args.quick_only:
        print(f"  full-hashed:   {stats.full_hashed}")
    if stats.errors:
        print(f"  unreadable:    {stats.errors} (skipped, see log)")
    print(f"\n{kind} duplicate groups: {summary['groups']}")
    print(f"  of which span both drives: {summary['cross_drive_groups']}")
    print(f"  redundant files:           {summary['redundant_files']}")
    print(f"  reclaimable space:         {_fmt_bytes(summary['wasted_bytes'])}")
    if args.quick_only:
        print(
            "\nNote: these are size + 128KB quick-hash matches (very strong, but not\n"
            "byte-confirmed). Re-run without --quick-only for full SHA-256 confirmation."
        )
    if args.out:
        print(f"\nDuplicate groups written to: {args.out}")
    return 0


def cmd_metadata(args: argparse.Namespace) -> int:
    log_path = setup_logging(args.db, verbose=args.verbose)
    conn = open_db(args.db)
    try:
        stats = metadataphase.run(conn, workers=args.workers, show_progress=not args.no_progress)
    finally:
        conn.close()

    print(f"\nMetadata extraction complete. Log: {log_path}")
    print(f"  images processed: {stats.images_processed}")
    print(f"  videos processed: {stats.videos_processed}")
    if stats.ffprobe_missing and stats.videos_pending:
        print(
            f"  ffprobe not found on PATH — {stats.videos_pending} video file(s) skipped.\n"
            "  Install ffmpeg and re-run 'metadata' to pick these up."
        )
    return 0


def cmd_phash(args: argparse.Namespace) -> int:
    log_path = setup_logging(args.db, verbose=args.verbose)
    conn = open_db(args.db)
    try:
        stats = phashphase.run(conn, workers=args.workers, show_progress=not args.no_progress)
        groups = phashphase.find_near_duplicates(conn, max_distance=args.max_distance)
        summary = phashphase.summarize(groups)
        if args.out:
            _write_groups_csv(groups, args.out)
    finally:
        conn.close()

    print(f"\npHash complete. Log: {log_path}")
    print(f"  hashed:     {stats.hashed}")
    if stats.errors:
        print(f"  unreadable: {stats.errors} (skipped, see log)")
    print(f"\nNear-duplicate groups: {summary['groups']}")
    print(f"  of which span both drives:        {summary['cross_drive_groups']}")
    print(f"  of which are near-identical (<=5): {summary['flagged_groups']}")
    print(f"  files involved:                    {summary['files_in_groups']}")
    if args.out:
        print(f"\nNear-duplicate groups written to: {args.out}")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    log_path = setup_logging(args.db, verbose=args.verbose)
    conn = open_db(args.db)
    try:
        rows = reportphase.build_report(conn, max_distance=args.max_distance)
        reportphase.save_to_db(conn, rows)
        reportphase.write_csv(rows, args.out)
        summary = reportphase.summarize(rows)
    finally:
        conn.close()

    print(f"\nReport complete. Log: {log_path}")
    print(f"  duplicate groups:  {summary['groups']}")
    print(f"  of which cross-drive: {summary['cross_drive_groups']}")
    print(f"  redundant files:   {summary['redundant_files']}")
    print(f"  reclaimable space: {_fmt_bytes(summary['wasted_bytes'])}")
    print(f"\nReport written to: {args.out}")
    print(f"Report also saved to the 'report' table in {args.db}")
    print("\nThis is a suggestion only -- no files were moved or deleted.")
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    if args.undo is not None and (args.exact_only or args.report):
        print(
            "error: --undo cannot be combined with --exact-only or --report",
            file=sys.stderr,
        )
        return 2
    if args.exact_only and args.report:
        print("error: choose either --exact-only or --report, not both", file=sys.stderr)
        return 2

    log_path = setup_logging(args.db, verbose=args.verbose)
    conn = open_db(args.db)
    try:
        if args.undo is not None:
            target_batch = None if args.undo == -1 else args.undo
            try:
                res = quarantine.undo_batch(conn, batch_id=target_batch, dry_run=args.dry_run)
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
            if res["batch_id"] is None:
                print("\nNo quarantine batches to undo.")
                return 0
            if res.get("drive_disconnected"):
                print(f"error: {res['error']}", file=sys.stderr)
                return 1
            if args.dry_run:
                print(f"\nUndo dry run complete for batch #{res['batch_id']}. Log: {log_path}")
                print(f"  would restore: {res['would_restore']} file(s)")
                if res["conflicts"]:
                    print(f"  conflicts:     {res['conflicts']} (would be skipped safely)")
                if res["missing"]:
                    print(f"  missing:       {res['missing']} (no longer in quarantine)")
                for d in res["details"]:
                    if d["status"] == "would_restore":
                        print(f"  [would restore] {d['dest_path']} -> {d['source_path']}")
                print("\nDry run -- no files were moved.")
                return 0
            print(f"\nUndo complete for batch #{res['batch_id']}. Log: {log_path}")
            print(f"  restored:  {res['restored']}")
            if res["conflicts"]:
                print(f"  conflicts: {res['conflicts']} (kept safe in quarantine)")
            if res["missing"]:
                print(f"  missing:   {res['missing']} (no longer in quarantine)")
            if res["errors"]:
                print(f"  errors:    {res['errors']} (see log)")
            return 0

        if args.exact_only:
            mode = "exact_only"
        elif args.report:
            mode = "csv"
        else:
            mode = "approved"

        if mode == "approved":
            plan = quarantine.plan_quarantine(conn, mode="approved")
            if plan["total_files"] == 0:
                print(
                    "\nNo approved duplicate groups found in the database.\n"
                    "Review and approve groups via 'photodedupe ui', or run with "
                    "'--exact-only' (exact duplicates only) or '--report report.csv'."
                )
                return 0

        try:
            res = quarantine.apply_quarantine(
                conn,
                mode=mode,
                report_csv=args.report,
                dry_run=args.dry_run,
            )
        except (OSError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    finally:
        conn.close()

    if args.dry_run:
        print(f"\nDry run complete. Log: {log_path}")
        print(f"  would move:    {res['would_move']} file(s)")
        print(f"  space to free: {_fmt_bytes(res['total_bytes'])}")
        if res["skipped"]:
            print(f"  skipped:       {res['skipped']} file(s)")
        if res["quarantine_roots"]:
            print("  quarantine folder(s):")
            for root in res["quarantine_roots"]:
                print(f"    {root}")
        for d in res["details"]:
            if d["status"] == "would_move":
                print(f"  [would move] {d['source_path']} -> {d['dest_path']}")
        print("\nDry run -- no files were moved.")
        return 0

    if res["moved"] == 0:
        print(f"\nNo files were moved. Log: {log_path}")
        if res["skipped"]:
            print(f"  skipped: {res['skipped']} file(s)")
        if res["errors"]:
            print(f"  errors:  {res['errors']} file(s) (see log)")
        return 0

    print(f"\nQuarantine complete (batch #{res['batch_id']}). Log: {log_path}")
    print(f"  moved to quarantine: {res['moved']} file(s)")
    print(f"  space freed:         {_fmt_bytes(res['total_bytes'])}")
    if res["skipped"]:
        print(f"  skipped:             {res['skipped']} file(s)")
    if res["errors"]:
        print(f"  errors:              {res['errors']} file(s) (see log)")
    if res["quarantine_roots"]:
        print("  quarantine folder(s):")
        for root in res["quarantine_roots"]:
            print(f"    {root}")
    print(
        f"\nNothing was deleted. To restore everything, run:\n  photodedupe apply --db {args.db} --undo"
    )
    return 0


def cmd_ui(args: argparse.Namespace) -> int:
    if args.pick_folder:
        return ui_server.run_tk_folder_picker()

    log_path = setup_logging(args.db, verbose=args.verbose)
    handle = ui_server.create_server(
        args.db,
        host="127.0.0.1",
        port=args.port,
        open_browser=not args.no_browser,
    )
    print(f"Photo Dedupe UI running at: {handle.url}", flush=True)
    print(f"Database: {args.db}", flush=True)
    print(f"Log: {log_path}", flush=True)
    print("Press Ctrl+C to stop.", flush=True)
    try:
        handle.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Photo Dedupe UI...")
    finally:
        handle.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    # Avoid UnicodeEncodeError when stdout/stderr is redirected to a non-UTF-8 pipe on Windows.
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="replace")
            except Exception:
                pass
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
