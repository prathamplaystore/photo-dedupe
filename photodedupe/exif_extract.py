"""Phase 3 primitives — pull capture metadata out of a single file.

Images use Pillow's EXIF reader (HEIC via ``pillow_heif``, registered in
``imaging``). Video has no EXIF, so we shell out to ``ffprobe`` and read
``format.tags.creation_time`` / ``format.duration`` instead, per the spec.

Both extractors return an all-``None`` dict on any failure rather than
raising: the spec calls missing/corrupt EXIF (WhatsApp strips it) and
missing ffprobe/unreadable video *expected*, not errors, so a bad file must
never abort a multi-hour metadata pass.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import shutil
import subprocess

from PIL import ExifTags, Image, UnidentifiedImageError

from . import imaging  # noqa: F401 -- import for its HEIF-registration side effect

log = logging.getLogger("photodedupe.metadata")

FFPROBE_TIMEOUT = 30  # seconds; guards against a hung read on a flaky network share

_IMAGE_EMPTY = {"exif_datetime": None, "exif_camera": None, "exif_gps": None}
_VIDEO_EMPTY = {"exif_datetime": None, "media_duration": None}

_DEVICE_ERRNOS = frozenset(
    e
    for name in ("ENOENT", "EACCES", "EPERM", "EIO", "ENODEV", "ENXIO", "ESTALE")
    if (e := getattr(errno, name, None)) is not None
)
_DEVICE_WINERRORS = frozenset({2, 3, 5, 21, 55, 64, 1117, 1167, 1617})


def _is_access_error(path: str, exc: OSError) -> bool:
    """Return True if *exc* means the file is missing/unreadable, not corrupt."""
    if isinstance(exc, UnidentifiedImageError):
        return False
    if isinstance(exc, (FileNotFoundError, PermissionError)):
        return True
    if exc.errno in _DEVICE_ERRNOS:
        return True
    if getattr(exc, "winerror", None) in _DEVICE_WINERRORS:
        return True
    return not os.path.exists(path)


def _dms_to_decimal(dms) -> float | None:
    if not dms or len(dms) != 3:
        return None
    deg, minutes, seconds = dms
    return float(deg) + float(minutes) / 60 + float(seconds) / 3600


def _format_gps(gps_ifd) -> str | None:
    lat = _dms_to_decimal(gps_ifd.get(2))
    lon = _dms_to_decimal(gps_ifd.get(4))
    if lat is None or lon is None:
        return None
    if gps_ifd.get(1) == "S":
        lat = -lat
    if gps_ifd.get(3) == "W":
        lon = -lon
    return f"{lat:.6f},{lon:.6f}"


def extract_image_metadata(path: str) -> dict:
    """Read EXIF DateTimeOriginal / camera / GPS from an image.

    Returns ``{"_unreadable": True, ...}`` when the file cannot be accessed
    (missing, disconnected drive, permission denied) so callers do not mark
    it checked. Corrupt images (including ``UnidentifiedImageError``, which
    subclasses ``OSError``) return empty metadata without ``_unreadable``.
    """
    try:
        with Image.open(path) as img:
            exif = img.getexif()
            if not exif:
                return dict(_IMAGE_EMPTY)

            exif_ifd = exif.get_ifd(ExifTags.IFD.Exif)
            dt = exif_ifd.get(36867) or exif_ifd.get(36868) or exif.get(306)

            make = exif.get(271)
            model = exif.get(272)
            parts = [p.strip() for p in (make, model) if p and p.strip()]
            camera = " ".join(parts) if parts else None

            gps_ifd = exif.get_ifd(ExifTags.IFD.GPSInfo)
            gps = _format_gps(gps_ifd) if gps_ifd else None

            return {"exif_datetime": dt, "exif_camera": camera, "exif_gps": gps}
    except UnidentifiedImageError as exc:
        log.debug("corrupt/unrecognized image %s: %s", path, exc)
        return dict(_IMAGE_EMPTY)
    except OSError as exc:
        if _is_access_error(path, exc):
            log.warning("cannot access image %s: %s", path, exc)
            return {**_IMAGE_EMPTY, "_unreadable": True}
        log.debug("no usable EXIF for %s: %s", path, exc)
        return dict(_IMAGE_EMPTY)
    except Exception as exc:
        log.debug("no usable EXIF for %s: %s", path, exc)
        return dict(_IMAGE_EMPTY)


def ffprobe_path() -> str | None:
    return shutil.which("ffprobe")


def extract_video_metadata(path: str, *, ffprobe: str | None = None) -> dict:
    """Read creation_time / duration from a video via ``ffprobe``."""
    if not os.path.exists(path):
        log.warning("cannot access video %s: file not found", path)
        return {**_VIDEO_EMPTY, "_unreadable": True}
    ffprobe = ffprobe or ffprobe_path()
    if not ffprobe:
        return dict(_VIDEO_EMPTY)
    try:
        proc = subprocess.run(
            [ffprobe, "-v", "quiet", "-print_format", "json", "-show_format", str(path)],
            capture_output=True,
            timeout=FFPROBE_TIMEOUT,
            text=True,
            check=False,
        )
        data = json.loads(proc.stdout or "{}")
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        log.debug("ffprobe failed for %s: %s", path, exc)
        return dict(_VIDEO_EMPTY)

    fmt = data.get("format") or {}
    tags = fmt.get("tags") or {}
    creation_time = tags.get("creation_time")
    duration = fmt.get("duration")
    try:
        duration = float(duration) if duration is not None else None
    except (TypeError, ValueError):
        duration = None
    return {"exif_datetime": creation_time, "media_duration": duration}
