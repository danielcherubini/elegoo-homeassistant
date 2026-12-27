"""ElegooEntity class."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    ATTRIBUTION,
    CONF_BRAND,
    CONF_EXTERNAL_IP,
    CONF_FIRMWARE,
    CONF_ID,
    CONF_IP,
    CONF_MODEL,
    CONF_NAME,
    CONF_PROXY_ENABLED,
    DOMAIN,
    WEBSOCKET_PORT,
)
from .coordinator import ElegooDataUpdateCoordinator
from .sdcp.models.printer import PrinterData


class ElegooPrinterEntity(CoordinatorEntity[ElegooDataUpdateCoordinator]):
    """ElegooEntity class."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True

    def __init__(self, coordinator: ElegooDataUpdateCoordinator) -> None:
        """Initialize."""
        super().__init__(coordinator)

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info with dynamically updated configuration URL."""
        config_data = self.coordinator.config_entry.data

        # Use config data (now kept in sync with printer via automatic updates)
        device_id = config_data[CONF_ID]
        device_name = config_data[CONF_NAME]
        device_model = config_data[CONF_MODEL]
        device_manufacturer = config_data[CONF_BRAND]
        # entry.data holds the version seen at setup; the printer's own value
        # is the live one and wins when it has reported it (#436).
        #
        # Read with getattr all the way down, not by dereferencing
        # ``config_entry.runtime_data``: core runs
        # ``object.__delattr__(self, "runtime_data")`` on a successful unload,
        # so the attribute is gone afterwards while this property — a plain
        # property, not a cached one — outlives the entry for any caller that
        # asks it later. A bare ``.runtime_data`` then raises AttributeError and
        # the ``or`` fallback below never gets its turn; the chain falls through
        # to the setup-time version instead.
        runtime_data = getattr(self.coordinator.config_entry, "runtime_data", None)
        live_printer = getattr(getattr(runtime_data, "api", None), "printer", None)
        device_firmware = (
            getattr(live_printer, "firmware", None) or config_data[CONF_FIRMWARE]
        )
        device_ip = config_data.get(CONF_IP)
        proxy_enabled = config_data.get(CONF_PROXY_ENABLED, False)

        # Build configuration URL
        configuration_url = None
        if device_ip:
            transport_type = config_data.get("transport_type", "")
            if transport_type == "jupiter_http":
                configuration_url = f"http://{device_ip}:8080"
            elif proxy_enabled:
                # Use centralized proxy with MainboardID query parameter
                external_ip = config_data.get(CONF_EXTERNAL_IP)
                proxy_ip = PrinterData.get_local_ip(device_ip, external_ip)
                configuration_url = f"http://{proxy_ip}:{WEBSOCKET_PORT}?id={device_id}"
            else:
                configuration_url = f"http://{device_ip}:{WEBSOCKET_PORT}"

        # Construct and return DeviceInfo
        return DeviceInfo(
            identifiers={(DOMAIN, device_id)},
            name=device_name,
            model=device_model,
            manufacturer=device_manufacturer,
            sw_version=device_firmware,
            serial_number=device_id,
            configuration_url=configuration_url,
        )

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return super().available
