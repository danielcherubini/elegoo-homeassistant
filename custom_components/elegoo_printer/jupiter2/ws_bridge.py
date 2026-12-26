"""
Static card serving + auto resource registration for the Jupiter 2 integration.

The WebSocket RTSP bridge was removed in favor of the standard HA camera entity
(ffmpeg RTSP→MJPEG with TCP transport). This module handles:
1. Serving the upload card JS as a static file.
2. Auto-registering the card as an HA frontend resource on integration setup,
   so the user does not need to manually add it.
"""

from __future__ import annotations

import logging
import pathlib
from typing import TYPE_CHECKING

from homeassistant.components.frontend import (
    add_extra_js_url,
    remove_extra_js_url,
)

from .const import JUPITER_UPLOAD_CARD_PATH

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from ..data import ElegooPrinterConfigEntry  # noqa: TID252

LOGGER: logging.Logger = logging.getLogger(__package__)


def setup_ws_bridge(
    hass: HomeAssistant,
    entry: ElegooPrinterConfigEntry,  # noqa: ARG001
) -> None:
    """
    Serve the upload card and register it as an HA frontend resource.

    1. Registers the card JS at /elegoo/jupiter2-upload-card.js (static path).
    2. Auto-creates the HA frontend resource so the card is available without
       manual setup. The resource is tracked in hass.data so it can be cleaned
       up on unload.
    """
    # 1. Serve the static file
    static_dir = pathlib.Path(__file__).parent / "static"
    card_path = static_dir / "jupiter2-upload-card.js"

    if not card_path.exists():
        LOGGER.warning("Jupiter 2 upload card not found at %s", card_path)
        return

    hass.http.register_static_path(
        JUPITER_UPLOAD_CARD_PATH, str(card_path), {"Cache-Control": "no-cache"}
    )
    LOGGER.debug("Serving Jupiter 2 upload card at %s", JUPITER_UPLOAD_CARD_PATH)

    # 2. Auto-register the HA frontend resource
    _ensure_resource(hass, JUPITER_UPLOAD_CARD_PATH)


def _ensure_resource(hass: HomeAssistant, url: str) -> None:
    """
    Create the frontend resource if it doesn't already exist.

    Uses the frontend component's extra-module-URL mechanism so the card JS is
    loaded on every page without a manual HA resource entry. The URL is tracked
    in hass.data so it can be removed on unload.
    """
    # Track so we don't create duplicate resources across entries
    if hass.data.get("_j2_upload_card_resource_url") == url:
        return

    hass.data["_j2_upload_card_resource_url"] = url
    add_extra_js_url(hass, url)
    LOGGER.info("Auto-registered Jupiter 2 upload card resource: %s", url)


def teardown_ws_bridge(
    hass: HomeAssistant,
    entry: ElegooPrinterConfigEntry,  # noqa: ARG001
) -> None:
    """
    Clean up the frontend resource on unload (best-effort).

    The entry parameter is kept for API consistency with setup_ws_bridge.
    """
    url = hass.data.get("_j2_upload_card_resource_url")
    if not url:
        return
    try:
        remove_extra_js_url(hass, url)
        LOGGER.debug("Removed Jupiter 2 upload card resource: %s", url)
    except (KeyError, ValueError) as e:
        LOGGER.warning("Error removing Jupiter 2 resource %s: %s", url, e)
    del hass.data["_j2_upload_card_resource_url"]
