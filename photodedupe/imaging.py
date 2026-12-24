"""Shared Pillow setup for Phases 3–4.

Registers the HEIC/HEIF opener exactly once so ``PIL.Image.open`` can read
iPhone-native photos, per the spec's HEIC edge case. Imported by both
``exif_extract`` and ``phashphase`` rather than each registering it
separately.
"""

from __future__ import annotations

import pillow_heif

pillow_heif.register_heif_opener()
