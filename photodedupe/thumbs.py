"""On-demand EXIF-transposed thumbnail generator with bounded disk cache.

Imports ``photodedupe.imaging`` so iPhone ``.heic`` / ``.heif`` files decode
natively through ``pillow-heif``. Videos and unreadable/corrupt images return
clean inline SVG placeholders without requiring ``ffmpeg`` or crashing.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import threading
from pathlib import Path

from PIL import Image, ImageOps

from . import imaging  # noqa: F401 -- registers pillow-heif opener
from .constants import VIDEO_EXTENSIONS

log = logging.getLogger("photodedupe.thumbs")

DEFAULT_MAX_DIM = 480
JPEG_QUALITY = 82
MAX_CACHE_FILES = 2000
MAX_CACHE_BYTES = 200 * 1024 * 1024

# Look B dark photo mat background (#111827) for alpha compositing.
_DARK_MAT_RGB = (17, 24, 39)

_PRUNE_LOCK = threading.Lock()

VIDEO_PLACEHOLDER_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 240" width="320" height="240">'
    b'<rect width="320" height="240" fill="#111827"/>'
    b'<circle cx="160" cy="104" r="34" fill="#1F2937" stroke="#64748B" stroke-width="2"/>'
    b'<polygon points="150,88 150,120 178,104" fill="#F8FAFC"/>'
    b'<text x="160" y="168" text-anchor="middle" fill="#CBD5E1" '
    b'font-family="-apple-system, BlinkMacSystemFont, Segoe UI, Roboto, sans-serif" '
    b'font-size="16" font-weight="600">Video</text>'
    b"</svg>"
)

UNAVAILABLE_PLACEHOLDER_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 240" width="320" height="240">'
    b'<rect width="320" height="240" fill="#111827"/>'
    b'<rect x="122" y="68" width="76" height="56" rx="6" fill="none" '
    b'stroke="#64748B" stroke-width="2"/>'
    b'<line x1="130" y1="116" x2="190" y2="76" stroke="#64748B" stroke-width="2"/>'
    b'<text x="160" y="158" text-anchor="middle" fill="#CBD5E1" '
    b'font-family="-apple-system, BlinkMacSystemFont, Segoe UI, Roboto, sans-serif" '
    b'font-size="15" font-weight="500">Preview unavailable</text>'
    b"</svg>"
)


def default_cache_dir(db_path: str | Path) -> Path:
    """Return the default thumbnail cache directory sibling to *db_path*."""
    return Path(db_path).resolve().parent / ".photodedupe_thumbs"


def cache_key(file_id: int, size_bytes: int, mtime: float, max_dim: int = DEFAULT_MAX_DIM) -> str:
    raw = f"{file_id}:{size_bytes}:{mtime}:{max_dim}".encode()
    return hashlib.sha256(raw).hexdigest()


def _to_rgb(img: Image.Image) -> Image.Image:
    """Convert any Pillow image mode to RGB, compositing transparency onto #111827."""
    has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
    if has_alpha:
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, _DARK_MAT_RGB)
        bg.paste(rgba, mask=rgba.getchannel("A"))
        return bg
    if img.mode != "RGB":
        return img.convert("RGB")
    return img


def _prune_cache(cache_dir: Path) -> None:
    """Evict oldest cached thumbnails when limits are exceeded."""
    if not _PRUNE_LOCK.acquire(blocking=False):
        return
    try:
        entries: list[tuple[float, int, Path]] = []
        total_bytes = 0
        try:
            with os.scandir(cache_dir) as it:
                for entry in it:
                    if not entry.name.endswith(".jpg") or entry.name.startswith(".tmp-"):
                        continue
                    try:
                        st = entry.stat()
                    except OSError:
                        continue
                    entries.append((st.st_mtime, st.st_size, Path(entry.path)))
                    total_bytes += st.st_size
        except OSError:
            return

        if len(entries) <= MAX_CACHE_FILES and total_bytes <= MAX_CACHE_BYTES:
            return

        entries.sort(key=lambda item: item[0])
        count = len(entries)
        for _mtime, size, path in entries:
            if count <= MAX_CACHE_FILES and total_bytes <= MAX_CACHE_BYTES:
                break
            try:
                path.unlink(missing_ok=True)
                count -= 1
                total_bytes -= size
            except OSError:
                continue
    finally:
        _PRUNE_LOCK.release()


def _write_cache_atomic(cache_dir: Path, cached_path: Path, data: bytes) -> None:
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        log.debug("cannot create thumbnail cache dir %s: %s", cache_dir, exc)
        return

    tmp_name = f".tmp-{cached_path.stem}-{os.getpid()}-{threading.get_ident()}.jpg"
    tmp_path = cache_dir / tmp_name
    try:
        tmp_path.write_bytes(data)
        os.replace(tmp_path, cached_path)
    except OSError as exc:
        log.debug("cannot write thumbnail cache %s: %s", cached_path, exc)
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
    else:
        _prune_cache(cache_dir)


def get_thumbnail(
    path: str,
    file_id: int,
    size_bytes: int,
    mtime: float,
    cache_dir: Path,
    *,
    max_dim: int = DEFAULT_MAX_DIM,
) -> tuple[bytes, str]:
    """Return ``(image_bytes, content_type)`` for a photo or video file."""
    ext = os.path.splitext(path)[1].lower()
    if ext in VIDEO_EXTENSIONS:
        return VIDEO_PLACEHOLDER_SVG, "image/svg+xml"

    cache_dir = Path(cache_dir)
    key = cache_key(file_id, size_bytes, mtime, max_dim)
    cached_path = cache_dir / f"{key}.jpg"

    if cached_path.is_file():
        try:
            return cached_path.read_bytes(), "image/jpeg"
        except OSError:
            pass

    try:
        with Image.open(path) as img:
            if (img.format or "").upper() == "JPEG":
                img.draft("RGB", (max_dim, max_dim))
            transposed = ImageOps.exif_transpose(img)
            rgb = _to_rgb(transposed)
            rgb.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=JPEG_QUALITY, optimize=True)
            data = buf.getvalue()
    except Exception as exc:
        log.debug("thumbnail unavailable for %s: %s", path, exc)
        return UNAVAILABLE_PLACEHOLDER_SVG, "image/svg+xml"

    _write_cache_atomic(cache_dir, cached_path, data)
    return data, "image/jpeg"
