"""
Serve the Jupiter 2 upload card and the chamber snapshot dialog.

The WebSocket RTSP bridge was removed in favor of the standard HA camera entity
(ffmpeg RTSP→MJPEG with TCP transport). This module handles:
1. Serving both JavaScript modules via async_register_static_paths.
2. Registering the card as a Lovelace resource so it
   appears in Settings → Dashboards → Resources, following the ha-bambulab
   pattern. The resource URL is versioned for cache-busting.
3. Loading the snapshot's more-info element through the frontend, including
   on device pages where Lovelace resources are not loaded.

Lifecycle:
- async_register() is called from async_setup_entry for each Jupiter2Client.
- async_unregister() is called from async_remove_entry after the last Jupiter 2
  config entry is deleted. It removes both modules (static path
  removal is best-effort — aiohttp has no public route removal API).
"""

from __future__ import annotations

import asyncio
import logging
import pathlib
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from homeassistant.components import frontend
from homeassistant.components.http import StaticPathConfig

from .const import (
    JUPITER_SNAPSHOT_MODULE,
    JUPITER_UPLOAD_CARD_PATH,
    JUPITER_UPLOAD_CARD_VERSION,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from ..data import ElegooPrinterConfigEntry  # noqa: TID252

LOGGER: logging.Logger = logging.getLogger(__package__)

# The URL base under which the static directory is served.
_URL_BASE, _CARD_FILENAME = JUPITER_UPLOAD_CARD_PATH.rsplit("/", 1)
_CARD_VERSION = JUPITER_UPLOAD_CARD_VERSION
_SNAPSHOT_FILENAME = JUPITER_SNAPSHOT_MODULE.split("?", 1)[0].rsplit("/", 1)[1]


def _static_dir() -> pathlib.Path:
    """Return the path to the jupiter2/static/ directory."""
    return pathlib.Path(__file__).parent / "static"


def _card_url() -> str:
    """Return the versioned URL of the upload card."""
    return f"{_URL_BASE}/{_CARD_FILENAME}?v={_CARD_VERSION}"


def _card_path() -> str:
    """Return the unversioned path of the upload card."""
    return JUPITER_UPLOAD_CARD_PATH


class Jupiter2CardRegistration:
    """
    Register the snapshot dialog and the Lovelace upload card.

    Mirrors the ha-bambulab ``BambuLabCardRegistration`` pattern:
    - ``async_register_bambu_path()`` → ``async_register_static_path()``
    - ``async_register_bambu_cards()`` → ``async_register_cards()``
    - ``async_unregister()`` → ``async_unregister()``
    """

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the card registration."""
        self.hass = hass

    @property
    def lovelace_resources(self) -> Any:
        """Return the Lovelace resources collection."""
        return self.hass.data["lovelace"].resources

    @property
    def lovelace_resource_mode(self) -> str:
        """Return the Lovelace resource mode."""
        lovelace = self.hass.data["lovelace"]
        if hasattr(lovelace, "resource_mode"):
            return lovelace.resource_mode
        if hasattr(lovelace, "mode"):
            return lovelace.mode
        return lovelace["mode"]

    async def async_register(self) -> None:
        """Load each available module without blocking printer setup."""
        try:
            await self.async_register_static_path()
            modules = self.hass.data.get(frontend.DATA_EXTRA_MODULE_URL)
            if not (_static_dir() / _SNAPSHOT_FILENAME).is_file():
                LOGGER.warning(
                    "Missing Jupiter 2 snapshot dialog: %s", _SNAPSHOT_FILENAME
                )
            elif modules is not None and JUPITER_SNAPSHOT_MODULE not in modules.urls:
                frontend.add_extra_js_url(self.hass, JUPITER_SNAPSHOT_MODULE)

            if not (_static_dir() / _CARD_FILENAME).is_file():
                LOGGER.warning("Missing Jupiter 2 upload card: %s", _CARD_FILENAME)
                return
            if self.lovelace_resource_mode == "storage":
                await self.async_load_lovelace_resources()
                await self.async_register_cards()
            else:
                LOGGER.debug(
                    "Not installing the Jupiter 2 upload card because Lovelace "
                    "resources are in %s mode",
                    self.lovelace_resource_mode,
                )
        except Exception:
            LOGGER.exception("Failed to register Jupiter 2 frontend resources")

    async def async_register_static_path(self) -> None:
        """Serve the shared JavaScript directory once."""
        static_dir = _static_dir()
        if not static_dir.exists():
            LOGGER.error("Jupiter 2 static directory does not exist: %s", static_dir)
            return
        # Home Assistant can keep the static route across config-entry reloads.
        with suppress(RuntimeError):
            await self.hass.http.async_register_static_paths(
                [StaticPathConfig(_URL_BASE, str(static_dir), cache_headers=False)]
            )

    async def async_load_lovelace_resources(self) -> None:
        """Load the resources now instead of waiting for a browser to do it."""
        if self.lovelace_resources.loaded:
            return
        await self.lovelace_resources.async_get_info()
        # A dashboard that asked while we were loading shares our read, but
        # stores its result after us. Let it finish so it doesn't undo what
        # we change next.
        await asyncio.sleep(0)

    async def async_register_cards(self) -> None:
        """Create or update the Lovelace resource for the upload card."""
        url = _card_url()
        path = _card_path()

        # Find existing resources for this card
        existing = [
            resource
            for resource in self.lovelace_resources.async_items()
            if resource["url"].startswith(path)
        ]

        for res in existing:
            res_url = res["url"].split("?")[0]
            if res_url == path:
                # Check version
                res_version = self._get_resource_version(res["url"])
                if res_version != _CARD_VERSION:
                    await self.lovelace_resources.async_update_item(
                        res.get("id"),
                        {"res_type": "module", "url": url},
                    )
                    LOGGER.debug("Updated Jupiter 2 upload card resource to %s", url)
                return

        # Not registered — create it
        await self.lovelace_resources.async_create_item(
            {"res_type": "module", "url": url}
        )
        LOGGER.debug("Registered Jupiter 2 upload card resource at %s", url)

    @staticmethod
    def _get_resource_version(url: str) -> str:
        """Extract the version from a versioned resource URL."""
        try:
            return url.split("?")[1].replace("v=", "")
        except (IndexError, ValueError):
            return "0"

    async def async_unregister(self) -> None:
        """Retire both frontend resources when the last printer is removed."""
        modules = self.hass.data.get(frontend.DATA_EXTRA_MODULE_URL)
        if modules is not None and JUPITER_SNAPSHOT_MODULE in modules.urls:
            frontend.remove_extra_js_url(self.hass, JUPITER_SNAPSHOT_MODULE)
        if self.lovelace_resource_mode != "storage":
            return
        await self.async_load_lovelace_resources()
        path = _card_path()
        for resource in self.lovelace_resources.async_items():
            if str(resource["url"]).startswith(path):
                await self.lovelace_resources.async_delete_item(resource.get("id"))
                LOGGER.debug("Removed Jupiter 2 upload card resource")


async def setup_ws_bridge(
    hass: HomeAssistant,
    entry: ElegooPrinterConfigEntry,  # noqa: ARG001
) -> None:
    """Finish loading both modules before config entry setup returns."""
    await Jupiter2CardRegistration(hass).async_register()


async def teardown_ws_bridge(
    hass: HomeAssistant,
    entry: ElegooPrinterConfigEntry,  # noqa: ARG001
) -> None:
    """Clean up frontend resources when the last Jupiter 2 entry is removed."""
    try:
        await Jupiter2CardRegistration(hass).async_unregister()
    except Exception:
        # Resource cleanup must not make config-entry removal fail.
        LOGGER.exception("Failed to remove Jupiter 2 frontend resources")
