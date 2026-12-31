# SPDX-License-Identifier: GPL-3.0-or-later
"""Small Pillow helpers shared by the GUI, the CLI and the renderer. Qt-free."""
from __future__ import annotations

import logging

from PIL import Image, ImageOps

_log = logging.getLogger(__name__)


def upright(image: Image.Image) -> Image.Image:
    """Return *image* with its EXIF orientation applied to the pixels.

    Phones store a portrait photo as landscape pixels plus an orientation
    tag. File managers and browsers honour the tag; Pillow and QPixmap
    don't, so such a photo went on the air sideways. Unreadable EXIF data
    leaves the image as it is.
    """
    try:
        return ImageOps.exif_transpose(image)
    except Exception as exc:  # noqa: BLE001 — a broken tag must not lose the photo
        _log.debug("could not apply EXIF orientation: %s", exc)
        return image


__all__ = ["upright"]
