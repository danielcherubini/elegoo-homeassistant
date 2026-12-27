"""Decode Jupiter history thumbnails into browser-readable images."""

from __future__ import annotations

import base64
from functools import lru_cache
from io import BytesIO
from typing import Any

from PIL import Image

_MAX_PIXELS = 1024 * 1024
_MAX_ENCODED_SIZE = 4 * _MAX_PIXELS


def history_thumbnails(records: list[dict[str, Any]]) -> list[str | None]:
    """Normalize a history response in an executor, keeping record order."""
    thumbnails = []
    for record in records:
        encoded = record.get("image_b64")
        width, height = record.get("image_w"), record.get("image_h")
        if (
            not isinstance(encoded, str)
            or not encoded
            or len(encoded) > _MAX_ENCODED_SIZE
        ):
            thumbnails.append(None)
            continue
        if type(width) is not int or type(height) is not int:
            width = height = None
        thumbnails.append(_decode_thumbnail(encoded, width, height))
    return thumbnails


@lru_cache(maxsize=64)
def _decode_thumbnail(
    encoded: str, width: int | None, height: int | None
) -> str | None:
    """Convert little-endian RGB565 pixels, or preserve a valid JPEG/PNG."""
    try:
        content = base64.b64decode(encoded, validate=True)
    except ValueError:
        return None

    # Some firmware/slicers may supply an encoded image instead of raw pixels.
    if content.startswith((b"\xff\xd8", b"\x89PNG\r\n\x1a\n")):
        try:
            with Image.open(BytesIO(content)) as image:
                if image.width * image.height > _MAX_PIXELS:
                    return None
                image.load()
                mime = Image.MIME.get(image.format)
            if mime in ("image/jpeg", "image/png"):
                return f"data:{mime};base64,{encoded}"
        except (OSError, ValueError, Image.DecompressionBombError):
            pass

    if (
        width is None
        or height is None
        or width <= 0
        or height <= 0
        or width * height > _MAX_PIXELS
        or len(content) != width * height * 2
    ):
        return None
    # BGR;16 is Pillow's little-endian RGB565 decoder: red occupies bits 11-15.
    with Image.frombytes("RGB", (width, height), content, "raw", "BGR;16") as image:
        output = BytesIO()
        image.save(output, format="PNG")
    return (
        f"data:image/png;base64,{base64.b64encode(output.getvalue()).decode('ascii')}"
    )
