"""Single-writer background pipeline orchestrator for the local Web UI.

Runs the read-only discovery pipeline (inventory -> hashing -> metadata ->
perceptual hashing -> report) on a single background worker thread while
exposing pause, resume, cancel, drive-disconnect detection, and instant
report re-grouping.

All SQLite mutations across the server serialize through ``ScanRunner.write_lock``
(never held across pause waits, so Settings and review decisions remain responsive
while paused).
"""

from __future__ import annotations

import copy
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Iterable
from pathlib import Path

from . import db, hashphase, inventory, metadataphase, phashphase, reportphase

log = logging.getLogger("photodedupe.runner")

STAGE_TEMPLATES: tuple[dict, ...] = (
    {
        "id": "scan",
        "label": "Finding photos & videos",
        "status": "waiting",
        "done": 0,
        "total": None,
        "detail": "",
    },
    {
        "id": "hash",
        "label": "Checking exact copies",
        "status": "waiting",
        "done": 0,
        "total": 0,
        "detail": "",
    },
    {
        "id": "metadata",
        "label": "Reading photo dates",
        "status": "waiting",
        "done": 0,
        "total": 0,
        "detail": "",
    },
    {
        "id": "phash",
        "label": "Spotting smaller & similar copies",
        "status": "waiting",
        "done": 0,
        "total": 0,
        "detail": "",
    },
)


class BusyError(RuntimeError):
    """Raised when an operation cannot run while a scan is actively running."""


def disconnected_message(path: str) -> str:
    """Return the calm plain-voice message for a disconnected drive root."""
    return (
        f"Couldn't reach {path} because the drive was disconnected. "
        "Plug it back in and click Resume — your progress is saved."
    )


def _fresh_stages() -> list[dict]:
    return [dict(stage) for stage in STAGE_TEMPLATES]


def _strip_surrounding_quotes(raw: str) -> str:
    text = raw.strip()
    while len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        text = text[1:-1].strip()
    return text


def _normalize_drives(drives: Iterable[tuple[str, str] | dict]) -> list[tuple[str, str]]:
    normalized: list[tuple[str, str]] = []
    seen_canonical: set[str] = set()
    for idx, entry in enumerate(drives):
        if isinstance(entry, dict):
            raw_label = str(entry.get("label") or "").strip()
            raw_path = _strip_surrounding_quotes(str(entry.get("path") or ""))
        else:
            raw_label, raw_path_val = entry
            raw_label = str(raw_label or "").strip()
            raw_path = _strip_surrounding_quotes(str(raw_path_val or ""))
        if not raw_path:
            raise ValueError("Each photo folder must have a non-empty path.")
        if not os.path.isabs(raw_path) and not os.path.exists(raw_path):
            raise ValueError(
                f"We couldn't find a folder named {raw_path!r}. "
                "Click Choose folder… or paste the full folder path."
            )
        abs_path = os.path.abspath(raw_path)
        if os.path.isfile(abs_path):
            raise ValueError(
                f"{abs_path} is a single file — choose the folder containing your photos instead."
            )
        canonical = os.path.normcase(os.path.realpath(abs_path))
        if canonical in seen_canonical:
            continue
        seen_canonical.add(canonical)
        label = raw_label or f"drive_{chr(ord('a') + len(normalized))}"
        normalized.append((label, abs_path))
    if not normalized:
        raise ValueError("Select at least one photo folder to scan.")
    return normalized


class ScanRunner:
    """Coordinates background scans and serializes SQLite writes."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.write_lock = threading.Lock()
        self.pause_event = threading.Event()
        self.cancel_event = threading.Event()

        self._state_lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._state: str = "idle"
        self._drives: list[dict[str, str]] = []
        self._stages: list[dict] = _fresh_stages()
        self._error: str | None = None
        self._disconnected_path: str | None = None
        self._thread: threading.Thread | None = None
        self._disconnect_in_stage: bool = False

    def is_running(self) -> bool:
        with self._state_lock:
            return self._state == "running"

    def is_busy(self) -> bool:
        """True while a scan is active, paused, or waiting on a disconnected drive."""
        with self._state_lock:
            return self._state in ("running", "paused", "disconnected")

    def _status_unlocked(self) -> dict:
        return {
            "state": self._state,
            "drives": copy.deepcopy(self._drives),
            "stages": copy.deepcopy(self._stages),
            "error": self._error,
            "disconnected_path": self._disconnected_path,
        }

    def status(self) -> dict:
        """Return a thread-safe snapshot of the runner state."""
        with self._state_lock:
            return self._status_unlocked()

    def _find_missing_drive(self, drives: list[tuple[str, str]]) -> str | None:
        for _label, root in drives:
            if not os.path.exists(root):
                return root
        return None

    def _set_stage(self, stage_id: str, **updates) -> None:
        with self._state_lock:
            for stage in self._stages:
                if stage["id"] == stage_id:
                    stage.update(updates)
                    break

    def _mark_disconnected(self, missing_path: str) -> None:
        self.pause_event.set()
        with self._state_lock:
            self._state = "disconnected"
            self._disconnected_path = missing_path
            self._error = disconnected_message(missing_path)
            self._disconnect_in_stage = True
            for stage in self._stages:
                if stage["status"] == "running":
                    stage["status"] = "paused"

    def _mark_cancelled(self) -> None:
        with self._state_lock:
            self._state = "idle"
            self._error = None
            self._disconnected_path = None
            for stage in self._stages:
                if stage["status"] in ("running", "paused"):
                    stage["status"] = "waiting"

    def start(self, drives: Iterable[tuple[str, str] | dict]) -> dict:
        """Start a read-only background scan over *drives*.

        Validates that at least one drive is given and that every drive root
        exists. If any root is missing, sets ``state='disconnected'`` with the
        calm disconnected-drive message and returns cleanly.
        """
        drive_tuples = _normalize_drives(drives)

        with self._start_lock:
            # If a previous scan is paused/disconnected, cancel it cleanly first.
            with self._state_lock:
                if self._state == "running":
                    raise BusyError("A scan is already running.")
                old_thread = self._thread if self._thread and self._thread.is_alive() else None

            if old_thread is not None:
                self.cancel(wait=True, timeout=5.0)

            drive_dicts = [{"label": label, "path": path} for label, path in drive_tuples]
            missing = self._find_missing_drive(drive_tuples)
            if missing is not None:
                self.pause_event.set()
                self.cancel_event.clear()
                with self._state_lock:
                    self._drives = drive_dicts
                    self._stages = _fresh_stages()
                    self._state = "disconnected"
                    self._disconnected_path = missing
                    self._error = disconnected_message(missing)
                    self._thread = None
                return self.status()

            self.pause_event.clear()
            self.cancel_event.clear()
            with self._state_lock:
                self._drives = drive_dicts
                self._stages = _fresh_stages()
                self._state = "running"
                self._error = None
                self._disconnected_path = None
                self._disconnect_in_stage = False
                thread = threading.Thread(
                    target=self._run_worker,
                    args=(drive_tuples,),
                    name="photodedupe-scan",
                    daemon=True,
                )
                self._thread = thread
                thread.start()

            return self.status()

    def pause(self) -> dict:
        """Pause an active scan cleanly between chunks."""
        with self._state_lock:
            if self._state == "running":
                self.pause_event.set()
                self._state = "paused"
                for stage in self._stages:
                    if stage["status"] == "running":
                        stage["status"] = "paused"
        return self.status()

    def resume(self) -> dict:
        """Resume a paused or disconnected scan once all drive roots exist."""
        # Briefly acquire write_lock so any in-flight Settings/decision write
        # finishes cleanly before background scanning resumes writing.
        with self.write_lock, self._state_lock:
            if self._state not in ("paused", "disconnected"):
                return self._status_unlocked()
            drive_tuples = [(d["label"], d["path"]) for d in self._drives]
            missing = self._find_missing_drive(drive_tuples)
            if missing is not None:
                self._state = "disconnected"
                self._disconnected_path = missing
                self._error = disconnected_message(missing)
                return self._status_unlocked()

            self._state = "running"
            self._error = None
            self._disconnected_path = None
            for stage in self._stages:
                if stage["status"] == "paused":
                    stage["status"] = "running"

            need_spawn = self._thread is None or not self._thread.is_alive()
            if need_spawn and drive_tuples:
                self.pause_event.clear()
                self.cancel_event.clear()
                thread = threading.Thread(
                    target=self._run_worker,
                    args=(drive_tuples,),
                    name="photodedupe-scan",
                    daemon=True,
                )
                self._thread = thread
                thread.start()
            else:
                self.pause_event.clear()

            return self._status_unlocked()

    def cancel(self, *, wait: bool = False, timeout: float = 5.0) -> dict:
        """Cancel an active or paused scan cleanly."""
        self.cancel_event.set()
        self.pause_event.clear()
        with self._state_lock:
            thread = self._thread
        if wait and thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        with self._state_lock:
            if self._state in ("running", "paused", "disconnected"):
                self._state = "idle"
                self._error = None
                self._disconnected_path = None
                for stage in self._stages:
                    if stage["status"] in ("running", "paused"):
                        stage["status"] = "waiting"
        return self.status()

    def wait(self, timeout: float | None = None) -> bool:
        """Wait for the current worker thread to finish (primarily for tests)."""
        with self._state_lock:
            thread = self._thread
        if thread is None:
            return True
        thread.join(timeout=timeout)
        return not thread.is_alive()

    def regroup_report(
        self,
        conn: sqlite3.Connection | None = None,
        *,
        strategy: str = "keep_original",
    ) -> list[dict]:
        """Rebuild ``report`` using current DB settings without re-scanning."""
        with self.write_lock:
            if self.is_running():
                raise BusyError("Cannot re-group while a scan is running. Pause the scan first.")
            return self._regroup_unlocked(conn=conn, strategy=strategy)

    def _regroup_unlocked(
        self,
        conn: sqlite3.Connection | None = None,
        *,
        strategy: str = "keep_original",
    ) -> list[dict]:
        own_conn = conn is None
        target = db.open_db(self.db_path) if own_conn else conn
        try:
            settings = db.get_settings(target)
            rows = reportphase.build_report(
                target,
                max_distance=settings["similarity_distance"],
                near_matching_enabled=settings["near_matching_enabled"],
                strategy=strategy,
            )
            reportphase.save_to_db(target, rows)
            return rows
        finally:
            if own_conn:
                target.close()

    def _wait_if_paused_or_disconnected(self, drives: list[tuple[str, str]]) -> bool:
        """Check drive liveness and wait while paused. Returns True if cancelled."""
        missing = self._find_missing_drive(drives)
        if missing is not None:
            self._mark_disconnected(missing)

        while self.pause_event.is_set():
            if self.cancel_event.is_set():
                return True
            time.sleep(0.05)

        return self.cancel_event.is_set()

    def _make_progress_callback(self, stage_id: str, drives: list[tuple[str, str]]):
        def on_progress(info: dict) -> None:
            phase = info.get("phase", stage_id)
            done = info.get("done", 0)
            total = info.get("total")
            detail = ""
            if phase == "scan":
                dirs_scanned = info.get("dirs_scanned") or 0
                current_dir = str(info.get("current_dir") or "").strip()
                folder_name = os.path.basename(current_dir.rstrip("\\/")) or current_dir
                if len(folder_name) > 28:
                    folder_name = folder_name[:25] + "…"
                if dirs_scanned > 0 and folder_name:
                    detail = (
                        f"{done:,} files found · {dirs_scanned:,} "
                        f"{'folder' if dirs_scanned == 1 else 'folders'} · Checking {folder_name}"
                    )
                else:
                    detail = f"{done:,} files found"
            elif phase == "quick-hash":
                detail = "Quick check"
            elif phase == "full-hash":
                detail = "Confirming exact copies"
            elif phase == "metadata-images":
                detail = "Reading photo dates"
            elif phase == "metadata-video":
                detail = "Reading video dates"
            elif phase == "phash":
                detail = "Comparing photos"

            self._set_stage(stage_id, done=done, total=total, detail=detail)

            # Check drive root liveness on every chunk progress update (especially
            # when errors occur). Corrupt files leave roots mounted, so they never
            # trigger a disconnected state.
            missing = self._find_missing_drive(drives)
            if missing is not None:
                self._mark_disconnected(missing)

        return on_progress

    def _run_stage_with_disconnect_retry(
        self,
        stage_id: str,
        drives: list[tuple[str, str]],
        fn,
    ):
        """Execute a pipeline phase, pausing and retrying if a drive disconnects mid-phase."""
        if self._wait_if_paused_or_disconnected(drives):
            return None

        self._set_stage(stage_id, status="running")
        while True:
            with self._state_lock:
                self._disconnect_in_stage = False

            result = fn()

            if getattr(result, "cancelled", False) or self.cancel_event.is_set():
                return None

            missing = self._find_missing_drive(drives)
            if missing is not None:
                self._mark_disconnected(missing)
                if self._wait_if_paused_or_disconnected(drives):
                    return None
                self._set_stage(stage_id, status="running")
                continue

            with self._state_lock:
                had_disconnect = self._disconnect_in_stage
            if had_disconnect:
                # Drive was unplugged during a chunk and later plugged back in &
                # resumed: re-run this idempotent phase once so files skipped in
                # the interrupted chunk are processed too.
                self._set_stage(stage_id, status="running")
                continue

            return result

    def _run_worker(self, drives: list[tuple[str, str]]) -> None:
        conn = db.open_db(self.db_path)
        try:
            # --- Stage 1: Inventory ---
            scan_cb = self._make_progress_callback("scan", drives)
            scan_stats = self._run_stage_with_disconnect_retry(
                "scan",
                drives,
                lambda: inventory.run(
                    conn,
                    drives,
                    show_progress=False,
                    on_progress=scan_cb,
                    cancel_event=self.cancel_event,
                    pause_event=self.pause_event,
                    replace_roots=True,
                ),
            )
            if scan_stats is None:
                self._mark_cancelled()
                return
            self._set_stage(
                "scan",
                status="done",
                done=scan_stats.seen,
                total=scan_stats.seen,
                detail=f"{scan_stats.seen:,} files found",
            )

            # --- Stage 2: Exact Hashing ---
            settings = db.get_settings(conn)
            workers = int(settings["workers"])
            hash_cb = self._make_progress_callback("hash", drives)
            hash_stats = self._run_stage_with_disconnect_retry(
                "hash",
                drives,
                lambda: hashphase.run(
                    conn,
                    workers=workers,
                    show_progress=False,
                    on_progress=hash_cb,
                    cancel_event=self.cancel_event,
                    pause_event=self.pause_event,
                ),
            )
            if hash_stats is None:
                self._mark_cancelled()
                return
            total_hashed = hash_stats.quick_hashed + hash_stats.full_hashed
            self._set_stage(
                "hash",
                status="done",
                done=total_hashed,
                total=total_hashed,
                detail="Exact copies checked",
            )

            # --- Stage 3: Metadata (Photo Dates) ---
            settings = db.get_settings(conn)
            workers = int(settings["workers"])
            meta_cb = self._make_progress_callback("metadata", drives)
            meta_stats = self._run_stage_with_disconnect_retry(
                "metadata",
                drives,
                lambda: metadataphase.run(
                    conn,
                    workers=workers,
                    show_progress=False,
                    on_progress=meta_cb,
                    cancel_event=self.cancel_event,
                    pause_event=self.pause_event,
                ),
            )
            if meta_stats is None:
                self._mark_cancelled()
                return
            total_meta = meta_stats.images_processed + meta_stats.videos_processed
            self._set_stage(
                "metadata",
                status="done",
                done=total_meta,
                total=total_meta,
                detail="Photo dates read",
            )

            # --- Stage 4: Perceptual Hashing (Near Matching) ---
            settings = db.get_settings(conn)
            workers = int(settings["workers"])
            if not settings["near_matching_enabled"]:
                self._set_stage(
                    "phash",
                    status="done",
                    done=0,
                    total=0,
                    detail="Skipped (turned off in Settings)",
                )
            else:
                phash_cb = self._make_progress_callback("phash", drives)
                phash_stats = self._run_stage_with_disconnect_retry(
                    "phash",
                    drives,
                    lambda: phashphase.run(
                        conn,
                        workers=workers,
                        show_progress=False,
                        on_progress=phash_cb,
                        cancel_event=self.cancel_event,
                        pause_event=self.pause_event,
                    ),
                )
                if phash_stats is None:
                    self._mark_cancelled()
                    return
                self._set_stage(
                    "phash",
                    status="done",
                    done=phash_stats.hashed,
                    total=phash_stats.hashed,
                    detail="Similar photos compared",
                )

            if self.cancel_event.is_set():
                self._mark_cancelled()
                return

            # --- Final Report Build ---
            settings = db.get_settings(conn)
            rows = reportphase.build_report(
                conn,
                max_distance=settings["similarity_distance"],
                near_matching_enabled=settings["near_matching_enabled"],
            )
            with self.write_lock:
                reportphase.save_to_db(conn, rows)

            with self._state_lock:
                self._state = "completed"
                self._error = None
                self._disconnected_path = None

        except Exception as exc:
            log.exception("background scan failed")
            missing = self._find_missing_drive(drives)
            if missing is not None:
                self._mark_disconnected(missing)
            else:
                with self._state_lock:
                    self._state = "error"
                    self._error = (
                        f"The scan stopped unexpectedly ({exc}). "
                        "Your progress is saved — click Resume or start again."
                    )
        finally:
            conn.close()
