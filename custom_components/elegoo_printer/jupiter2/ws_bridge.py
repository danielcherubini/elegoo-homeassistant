"""
Static card serving for the Jupiter 2 integration.

The WebSocket RTSP bridge was removed in favor of the standard HA camera
entity (ffmpeg RTSP→MJPEG with TCP transport). This module now only handles
serving the custom Lovelace upload card as a static file.
"""

from __future__ import annotations

import logging
import pathlib
from typing import TYPE_CHECKING

from .const import JUPITER_UPLOAD_CARD_PATH

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from ..data import ElegooPrinterConfigEntry  # noqa: TID252

LOGGER: logging.Logger = logging.getLogger(__package__)


def setup_ws_bridge(
    hass: HomeAssistant,
    entry: ElegooPrinterConfigEntry,  # noqa: ARG001
) -> None:
    """Serve the upload card. Registers the card JS at /local/jupiter2-upload-card.js so it can be loaded as an HA resource."""  # noqa: E501
    static_dir = pathlib.Path(__file__).parent / "static"
    card_path = static_dir / "jupiter2-upload-card.js"

    if not card_path.exists():
        LOGGER.warning("Jupiter 2 upload card not found at %s", card_path)
        return

    hass.http.register_static_path(
        JUPITER_UPLOAD_CARD_PATH, str(card_path), {"Cache-Control": "no-cache"}
    )


def teardown_ws_bridge(hass: HomeAssistant, entry: ElegooPrinterConfigEntry) -> None:
    """Teardown is a no-op (aiohttp has no public route removal API)."""
