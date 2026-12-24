"""photodedupe — cross-drive photo/video duplicate finder & organizer.

Review-only by design: scanning is read-only, and no file is ever moved or
deleted except by the explicit, separately-run ``apply`` step. See
``dedupe_spec.md`` for the full design.
"""

__version__ = "0.1.0"
