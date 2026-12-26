"""Image platform."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import TYPE_CHECKING

from homeassistant.components import camera
from homeassistant.components.image import Image, ImageEntity
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.elegoo_printer.entity import ElegooPrinterEntity
from custom_components.elegoo_printer.sdcp.models.enums import (
    ElegooPrintStatus,
    ProtocolVersion,
    TransportType,
)

from .const import CONF_CAMERA_ENABLED, DOMAIN, LOGGER
from .definitions import PRINTER_IMAGES
from .jupiter2.const import JUPITER_SNAPSHOT_ELEMENT

if TYPE_CHECKING:
    from datetime import datetime

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from custom_components.elegoo_printer.coordinator import ElegooDataUpdateCoordinator
    from custom_components.elegoo_printer.definitions import (
        ElegooPrinterSensorEntityDescription,
    )


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Register chamber snapshots and cover thumbnails for supported printers."""
    coordinator: ElegooDataUpdateCoordinator = config_entry.runtime_data.coordinator
    printer = coordinator.config_entry.runtime_data.api.printer
    if printer.transport_type == TransportType.JUPITER_HTTP:
        # No update_before_add: only a user request should start the camera.
        async_add_entities([ChamberSnapshot(hass, coordinator)])

    protocol_version = printer.protocol_version
    if (
        printer.transport_type != TransportType.JUPITER_HTTP
        and protocol_version not in (ProtocolVersion.V3, ProtocolVersion.CC2)
    ):
        LOGGER.debug(
            "Skipping cover images for unsupported printer (protocol: %s)",
            protocol_version,
        )
        return

    LOGGER.debug(f"Adding {len(PRINTER_IMAGES)} image entities")
    for image in PRINTER_IMAGES:
        async_add_entities(
            [CoverImage(hass, coordinator, image)],
            update_before_add=True,
        )


class ChamberSnapshot(ElegooPrinterEntity, ImageEntity):
    """A single chamber still, refreshed explicitly from the image dialog."""

    _attr_name = "Chamber Snapshot"
    _attr_icon = "mdi:camera-iris"

    def __init__(
        self, hass: HomeAssistant, coordinator: ElegooDataUpdateCoordinator
    ) -> None:
        """Keep only the last requested frame in memory."""
        super().__init__(coordinator)
        ImageEntity.__init__(self, hass=hass)
        self._attr_unique_id = coordinator.generate_unique_id("chamber_snapshot")
        self._attr_extra_state_attributes = {
            "custom_ui_more_info": JUPITER_SNAPSHOT_ELEMENT
        }
        self._camera_unique_id = coordinator.generate_unique_id("chamber_camera")
        self._attr_entity_registry_enabled_default = coordinator.config_entry.data.get(
            CONF_CAMERA_ENABLED, False
        )
        self._frame: bytes | None = None
        self._capture_lock = asyncio.Lock()

    @property
    def entity_picture(self) -> str | None:
        """Show the icon until the first frame is available."""
        return super().entity_picture if self._frame else None

    async def async_update(self) -> None:
        """Handle homeassistant.update_entity without polling the camera."""
        async with self._capture_lock:
            # Resolve on demand. Camera setup may run later, and the entity
            # ID can change if the user renames their camera.
            camera_id = er.async_get(self.hass).async_get_entity_id(
                "camera", DOMAIN, self._camera_unique_id
            )
            image = None
            if camera_id and self.available:
                with suppress(HomeAssistantError, TimeoutError):
                    image = await camera.async_get_image(
                        self.hass, camera_id, timeout=20
                    )
            if image and image.content:
                self._frame = image.content
                self._attr_content_type = image.content_type
                self._attr_image_last_updated = dt_util.utcnow()
            else:
                # Never present an older frame as a successful refresh.
                self._frame = None
                self._attr_image_last_updated = None

    async def async_image(self) -> bytes | None:
        """Serve the same still on every read until explicitly refreshed."""
        async with self._capture_lock:
            return self._frame


class CoverImage(ElegooPrinterEntity, ImageEntity):
    """Representation of an image entity."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: ElegooDataUpdateCoordinator,
        description: ElegooPrinterSensorEntityDescription,
    ) -> None:
        """
        Initialize a CoverImage entity for the Elegoo Printer.

        Sets up the entity with the provided Home Assistant instance, data coordinator, and entity description.
        Assigns a unique ID, sets the content type to PNG, and records the initial image update timestamp.
        """  # noqa: E501
        super().__init__(coordinator)
        ImageEntity.__init__(self, hass=hass)
        self.coordinator = coordinator
        self._image_filename = None
        self.image_url = None
        self._cached_task_id: str | None = (
            None  # Track which task the cached image is for
        )
        self._cached_image: Image | None = None
        self.entity_description = description
        unique_id = coordinator.generate_unique_id(self.entity_description.key)
        self._attr_unique_id = unique_id
        self._attr_image_last_updated: datetime | None = None
        self.api = coordinator.config_entry.runtime_data.api
        self._image_lock = asyncio.Lock()
        self._refresh_task: asyncio.Task | None = None

    @property
    def entity_picture(self) -> str | None:
        """Publish an image link only when there are bytes to serve."""
        return super().entity_picture if self._cached_image else None

    async def async_update(self) -> None:
        """Load the preview before the entity's state is published."""
        await self.async_image()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Refresh previews when print history or the current job changes."""
        if not self.available:
            super()._handle_coordinator_update()
            return
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = self.hass.async_create_task(self._refresh_cover())

    async def _refresh_cover(self) -> None:
        """Publish image availability after updating its cached content."""
        await self.async_update()
        self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        """Stop a pending image refresh when the entity is unloaded."""
        if self._refresh_task and not self._refresh_task.done():
            self._refresh_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._refresh_task
        await super().async_will_remove_from_hass()

    async def async_image(self) -> bytes | None:
        """Return bytes of an image."""
        async with self._image_lock:
            return await self._load_cover()

    async def _load_cover(self) -> bytes | None:
        """Use the current model preview, or Jupiter's latest job while idle."""
        include_last_task = False
        if self.api.printer.transport_type == TransportType.JUPITER_HTTP:
            status = self.api.client.printer_data.status
            include_last_task = status is not None and status.print_info.status in (
                ElegooPrintStatus.IDLE,
                ElegooPrintStatus.COMPLETE,
                ElegooPrintStatus.STOPPED,
            )
        task = await self.api.async_get_task(include_last_task=include_last_task)

        if not task or task.task_id != self._cached_task_id:
            # A new job must not inherit the previous model's picture.
            self._cached_image = None
            self._cached_task_id = None
            self.image_url = None
            self._attr_image_last_updated = None

        # Check if we need to fetch a new thumbnail
        # V3 printers reuse same URL (/thumb.jpg) but file changes per print
        # Compare task_id to detect new prints even with identical URLs
        if task and (
            task.task_id != self._cached_task_id or task.thumbnail != self.image_url
        ):
            if thumbnail_image := await self.api.async_get_thumbnail_image(task=task):
                self._attr_image_last_updated = thumbnail_image.get_last_update_time()
                self._cached_image = thumbnail_image.get_image()
                self.image_url = task.thumbnail
                self._cached_task_id = (
                    task.task_id
                )  # Cache task ID to detect new prints
                self._attr_content_type = thumbnail_image.get_content_type()
                return thumbnail_image.get_bytes()
            # Fetch failed but we have a cached image - return it instead of None
            # Better to show stale image briefly than nothing during transient errors
            if self._cached_image:
                return self._cached_image.content

        elif self._cached_image:
            return self._cached_image.content

        return None
