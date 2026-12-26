"""
Static card serving + Lovelace resource registration for the Jupiter 2 integration.

The WebSocket RTSP bridge was removed in favor of the standard HA camera entity
(ffmpeg RTSP→MJPEG with TCP transport). This module handles:
1. Serving the upload card JS as a static file (via async_register_static_paths).
2. Registering the card as a Lovelace resource (not add_extra_js_url) so it
   appears in Settings → Dashboards → Resources, following the ha-bambulab
   pattern. The resource is versioned (?v=1.0.0) for cache-busting.

Lifecycle:
- async_register() is called from async_setup_entry when the client is a
  Jupiter2Client. It serves the static path and creates/updates the Lovelace
  resource.
- async_unregister() is called from async_unload_entry. It removes the
  Lovelace resource (static path removal is best-effort — aiohttp has no
  public route removal API, but the handler is harmless after unload).
"""

from __future__ import annotations

import asyncio
import logging
import pathlib
from typing import TYPE_CHECKING, Any

from homeassistant.components.http import StaticPathConfig

from .const import JUPITER_UPLOAD_CARD_VERSION

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from ..data import ElegooPrinterConfigEntry  # noqa: TID252

LOGGER: logging.Logger = logging.getLogger(__package__)

# The URL base under which the static directory is served.
_URL_BASE = "/elegoo"
_CARD_FILENAME = "jupiter2-upload-card.js"
_CARD_VERSION = JUPITER_UPLOAD_CARD_VERSION


def _static_dir() -> pathlib.Path:
    """Return the path to the jupiter2/static/ directory."""
    return pathlib.Path(__file__).parent / "static"


def _card_url() -> str:
    """Return the versioned URL of the upload card."""
    return f"{_URL_BASE}/{_CARD_FILENAME}?v={_CARD_VERSION}"


def _card_path() -> str:
    """Return the unversioned path of the upload card."""
    return f"{_URL_BASE}/{_CARD_FILENAME}"


class Jupiter2CardRegistration:
    """
    Serve the Jupiter 2 upload card and register it as a Lovelace resource.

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
        """
        Serve the cards and add them to the Lovelace resources.

        The printer works without the cards, so a failure here is only logged.
        """
        LOGGER.info("Jupiter 2 card: starting async_register")
        try:
            await self.async_register_static_path()
            LOGGER.info("Jupiter 2 card: static path registered")
            try:
                mode = self.lovelace_resource_mode
            except (KeyError, AttributeError, TypeError) as exc:
                LOGGER.warning(
                    "Jupiter 2 card: cannot read Lovelace resource mode: %r", exc
                )
                return
            if mode == "storage":
                LOGGER.info(
                    "Jupiter 2 card: Lovelace in storage mode, registering cards"
                )
                await self.async_load_lovelace_resources()
                await self.async_register_cards()
                LOGGER.info("Jupiter 2 card: registration complete")
            else:
                LOGGER.info(
                    "Jupiter 2 card: Lovelace in %s mode, skipping registration",
                    mode,
                )
        except Exception:
            LOGGER.exception("Jupiter 2 card: failed to register")

    async def async_register_static_path(self) -> None:
        """Register the static path for the card JS if not already registered."""
        static_dir = _static_dir()
        if not static_dir.exists():
            LOGGER.error("Jupiter 2 static directory does not exist: %s", static_dir)
            return
        LOGGER.info(
            "Jupiter 2 card: registering static path %s → %s", _URL_BASE, static_dir
        )
        try:
            if hasattr(self.hass.http, "async_register_static_paths"):
                await self.hass.http.async_register_static_paths(
                    [StaticPathConfig(_URL_BASE, str(static_dir), cache_headers=False)]
                )
                LOGGER.info("Jupiter 2 card: async_register_static_paths succeeded")
            else:
                LOGGER.warning(
                    "Jupiter 2 card: async_register_static_paths not available, "
                    "falling back to register_static_path"
                )
                self.hass.http.register_static_path(
                    _URL_BASE + "/*", static_dir, cache_headers=False
                )
                LOGGER.info("Jupiter 2 card: register_static_path (sync) succeeded")
        except RuntimeError:
            LOGGER.info("Jupiter 2 card: static path already registered (RuntimeError)")
        except Exception:
            LOGGER.exception("Jupiter 2 card: failed to register static path")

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
        LOGGER.debug("Registering Lovelace resource for Jupiter 2 upload card")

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
                    LOGGER.debug(
                        "Updating Jupiter 2 upload card to version %s",
                        _CARD_VERSION,
                    )
                    await self.lovelace_resources.async_update_item(
                        res.get("id"),
                        {"res_type": "module", "url": url},
                    )
                else:
                    LOGGER.debug(
                        "Jupiter 2 upload card already registered as version %s",
                        _CARD_VERSION,
                    )
                return

        # Not registered — create it
        LOGGER.debug("Registering Jupiter 2 upload card as version %s", _CARD_VERSION)
        await self.lovelace_resources.async_create_item(
            {"res_type": "module", "url": url}
        )

    @staticmethod
    def _get_resource_version(url: str) -> str:
        """Extract the version from a versioned resource URL."""
        try:
            return url.split("?")[1].replace("v=", "")
        except (IndexError, ValueError):
            return "0"

    async def async_unregister(self) -> None:
        """Remove the Lovelace resource for the upload card."""
        if self.lovelace_resource_mode != "storage":
            return
        await self.async_load_lovelace_resources()
        path = _card_path()
        for resource in self.lovelace_resources.async_items():
            if str(resource["url"]).startswith(path):
                await self.lovelace_resources.async_delete_item(resource.get("id"))
                LOGGER.debug("Removed Jupiter 2 upload card resource")


def setup_ws_bridge(
    hass: HomeAssistant,
    entry: ElegooPrinterConfigEntry,  # noqa: ARG001
) -> None:
    """
    Serve the upload card and register it as a Lovelace resource.

    1. Registers the static path for the jupiter2/static/ directory.
    2. Creates/updates the Lovelace resource so the card is available without
       manual setup.
    """
    LOGGER.info("Setting up Jupiter 2 upload card")
    static_dir = _static_dir()
    card_path = static_dir / _CARD_FILENAME

    if not card_path.exists():
        LOGGER.warning("Jupiter 2 upload card not found at %s", card_path)
        return

    LOGGER.info("Jupiter 2 upload card found at %s, registering...", card_path)

    # Fire-and-forget: the registration is async but setup is sync.
    # The card works without registration, so failures are logged, not raised.
    hass.async_create_background_task(
        Jupiter2CardRegistration(hass).async_register(),
        "jupiter2-card-registration",
    )


def teardown_ws_bridge(
    hass: HomeAssistant,
    entry: ElegooPrinterConfigEntry,  # noqa: ARG001
) -> None:
    """
    Clean up the Lovelace resource on unload (best-effort).

    The entry parameter is kept for API consistency with setup_ws_bridge.
    """
    hass.async_create_background_task(
        Jupiter2CardRegistration(hass).async_unregister(),
        "jupiter2-card-unregistration",
    )
