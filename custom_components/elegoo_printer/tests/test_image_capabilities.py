"""Image registration follows transport capabilities as well as protocol."""

from unittest.mock import MagicMock

import pytest

from custom_components.elegoo_printer import image
from custom_components.elegoo_printer.definitions import PRINTER_IMAGES
from custom_components.elegoo_printer.sdcp.models.enums import (
    ProtocolVersion,
    TransportType,
)


@pytest.mark.parametrize(
    ("protocol", "transport", "expected_counts"),
    [
        (ProtocolVersion.V1, TransportType.JUPITER_HTTP, (len(PRINTER_IMAGES), 1)),
        (ProtocolVersion.V1, TransportType.MQTT, (0, 0)),
        (ProtocolVersion.V3, TransportType.WEBSOCKET, (len(PRINTER_IMAGES), 0)),
        (ProtocolVersion.CC2, TransportType.CC2_MQTT, (len(PRINTER_IMAGES), 0)),
    ],
)
async def test_image_platform_capabilities(
    hass, monkeypatch, protocol, transport, expected_counts
) -> None:
    """Add Jupiter covers and snapshots while preserving other printer behavior."""
    cover_count, snapshot_count = expected_counts
    coordinator = MagicMock()
    entry = coordinator.config_entry
    entry.runtime_data.coordinator = coordinator
    entry.data = {"camera_enabled": False}
    printer = entry.runtime_data.api.printer
    printer.protocol_version = protocol
    printer.transport_type = transport
    coordinator.generate_unique_id.side_effect = lambda key: f"printer_{key}"
    monkeypatch.setattr("homeassistant.components.image.get_async_client", MagicMock())
    add = MagicMock()
    await image.async_setup_entry(hass, entry, add)
    covers = []
    snapshots = []
    for call in add.call_args_list:
        for entity in call.args[0]:
            if isinstance(entity, image.CoverImage):
                covers.append(entity)
                assert call.kwargs["update_before_add"]
                assert entity.entity_registry_enabled_default
            if isinstance(entity, image.ChamberSnapshot):
                snapshots.append(entity)
                assert not call.kwargs.get("update_before_add", False)
    assert len(covers) == cover_count
    assert len(snapshots) == snapshot_count
    assert printer.protocol_version is protocol
    assert {entity.unique_id for entity in covers} == (
        {f"printer_{description.key}" for description in PRINTER_IMAGES}
        if cover_count
        else set()
    )
