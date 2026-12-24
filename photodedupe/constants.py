"""Shared constants."""

from __future__ import annotations

# Photo/video extensions we inventory (spec Phase 1). Lowercase, with leading
# dot, so they can be matched directly against ``os.path.splitext``.
MEDIA_EXTENSIONS: frozenset[str] = frozenset(
    {
        # images
        ".jpg",
        ".jpeg",
        ".png",
        ".heic",
        ".heif",
        ".webp",
        ".gif",
        ".bmp",
        ".tiff",
        # video
        ".mp4",
        ".mov",
        ".avi",
        ".mkv",
        ".3gp",
    }
)

# Image extensions eligible for perceptual hashing / EXIF (Phases 3–4). Kept
# here so later phases share one definition of "is this an image?".
IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".gif", ".bmp", ".tiff"}
)

VIDEO_EXTENSIONS: frozenset[str] = MEDIA_EXTENSIONS - IMAGE_EXTENSIONS

# Status progression for a row in ``files`` (spec: scanned -> hashed ->
# exif_done -> phash_done). Ordered so phases can query "not yet at status X".
STATUS_SCANNED = "scanned"
STATUS_HASHED = "hashed"
STATUS_EXIF_DONE = "exif_done"
STATUS_PHASH_DONE = "phash_done"
