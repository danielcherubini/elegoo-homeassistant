"""Jupiter cover previews while idle, printing, and awaiting history."""

import asyncio
import base64
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image as PillowImage

from custom_components.elegoo_printer.api import ElegooPrinterApiClient
from custom_components.elegoo_printer.definitions import PRINTER_IMAGES
from custom_components.elegoo_printer.image import CoverImage
from custom_components.elegoo_printer.jupiter2.client import Jupiter2Client
from custom_components.elegoo_printer.jupiter2.models import JupiterStatusMapper
from custom_components.elegoo_printer.sdcp.models.enums import (
    PrinterType,
    TransportType,
)


@pytest.fixture
async def cover(hass, monkeypatch):
    """Use the real Jupiter history mapper and shared thumbnail decoder."""
    buffer = BytesIO()
    PillowImage.new("RGB", (116, 116), color="blue").save(buffer, format="JPEG")
    jpeg = buffer.getvalue()
    record = {
        "uuid": "last-print",
        "name": "model.goo",
        "start_time": 1700000000,
        "state_id": 0,
        "image_b64": base64.b64encode(jpeg).decode("ascii"),
    }
    client = Jupiter2Client("192.0.2.1")
    client._http = MagicMock()
    client._is_connected = True
    client.api_key = "test-key"
    client.printer.transport_type = TransportType.JUPITER_HTTP
    client.printer_data.status = JupiterStatusMapper.map_status(
        {}, {"status": {"PrintInfo": {"Status": 0}}}, PrinterType.RESIN
    )
    client.get_print_history = AsyncMock(return_value=[record])
    await client.async_get_printer_historical_tasks()
    api = object.__new__(ElegooPrinterApiClient)
    api.client = client
    api.printer = client.printer
    api._fetch_thumbnail_from_url = AsyncMock()
    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.config_entry.runtime_data.api = api
    coordinator.generate_unique_id.return_value = "jupiter_cover_image"
    monkeypatch.setattr("homeassistant.components.image.get_async_client", MagicMock())
    entity = CoverImage(hass, coordinator, PRINTER_IMAGES[0])
    entity.hass = hass
    entity.entity_id = "image.jupiter_cover_image"
    entity.async_write_ha_state = MagicMock()
    hass.async_create_task = asyncio.create_task
    return SimpleNamespace(
        entity=entity, client=client, api=api, jpeg=jpeg, record=record
    )


async def test_idle_cover_uses_last_print(cover):
    """An idle printer serves its last history JPEG through HA's image proxy."""
    entity = cover.entity
    assert entity.entity_picture is None
    await entity.async_update()
    assert await entity.async_image() == cover.jpeg
    assert entity.content_type == "image/jpeg"
    assert entity.entity_id in entity.entity_picture
    assert entity.image_last_updated.timestamp() == cover.record["start_time"]
    assert entity.state == entity.image_last_updated.isoformat()
    cover.api._fetch_thumbnail_from_url.assert_not_awaited()


@pytest.mark.parametrize("history", [[], [{"uuid": "no-preview", "start_time": 1}]])
async def test_missing_preview_has_no_broken_link(cover, history):
    """Missing history and missing thumbnails leave the entity without a URL."""
    cover.client.printer_data.print_history = {}
    cover.client.get_print_history.return_value = history
    await cover.client.async_get_printer_historical_tasks()
    await cover.entity.async_update()
    assert await cover.entity.async_image() is None
    assert cover.entity.entity_picture is None
    assert cover.entity.state is None


async def test_new_print_clears_old_cover_and_refreshes_when_history_arrives(cover):
    """A new job waits for its own preview, then publishes it on a status update."""
    entity = cover.entity
    await entity.async_update()
    cover.client.printer_data.status = JupiterStatusMapper.map_status(
        {},
        {"status": {"PrintInfo": {"Status": 14, "Filename": "model.goo"}}},
        PrinterType.RESIN,
    )
    entity._handle_coordinator_update()
    await entity._refresh_task
    assert entity.entity_picture is None
    assert entity.state is None
    assert await entity.async_image() is None

    cover.client.get_print_history.return_value = [
        {**cover.record, "uuid": "new-print", "state_id": 1, "start_time": 1700001000}
    ]
    await cover.client.async_get_printer_historical_tasks()
    entity._handle_coordinator_update()
    await entity._refresh_task
    assert await entity.async_image() == cover.jpeg
    assert entity.entity_picture is not None
    assert entity.image_last_updated.timestamp() == 1700001000
    assert entity.async_write_ha_state.call_count == 2


async def test_active_print_without_filename_does_not_show_last_job(cover):
    """Incomplete live status must not reuse an unrelated previous model."""
    cover.client.printer_data.status = JupiterStatusMapper.map_status(
        {}, {"status": {"PrintInfo": {"Status": 14}}}, PrinterType.RESIN
    )
    await cover.entity.async_update()
    assert await cover.entity.async_image() is None
    assert cover.entity.entity_picture is None


async def test_running_job_serves_decodable_rgb565_history(cover):
    """Exercise the measured 116x116 raw format through history, API and entity."""
    raw = bytes.fromhex("00f8") * (116 * 116)
    assert len(raw) == 26912
    cover.client.get_print_history.return_value = [
        {
            **cover.record,
            "state_id": 1,
            "image_b64": base64.b64encode(raw).decode(),
            "image_w": 116,
            "image_h": 116,
        }
    ]
    cover.client.printer_data.status = JupiterStatusMapper.map_status(
        {},
        {"status": {"PrintInfo": {"Status": 14, "Filename": "model.goo"}}},
        PrinterType.RESIN,
    )
    await cover.client.async_get_printer_historical_tasks()
    await cover.entity.async_update()
    content = await cover.entity.async_image()
    assert cover.entity.content_type == "image/png"
    assert cover.entity.entity_picture is not None
    with PillowImage.open(BytesIO(content)) as decoded:
        decoded.load()
        assert decoded.format == "PNG"
        assert decoded.size == (116, 116)
        assert decoded.getpixel((0, 0)) == (255, 0, 0)
    cover.api._fetch_thumbnail_from_url.assert_not_awaited()


@pytest.mark.parametrize("transport", [TransportType.WEBSOCKET, TransportType.CC2_MQTT])
async def test_other_transports_keep_current_task_selection(cover, transport):
    """Only Jupiter gains the idle history fallback."""
    cover.api.printer.transport_type = transport
    await cover.entity.async_update()
    assert await cover.entity.async_image() is None
    assert cover.entity.entity_picture is None


async def test_cover_refresh_is_coalesced_and_cancelled_on_unload(cover):
    """Repeated updates share a refresh, which cannot outlive the image entity."""
    started = asyncio.Event()

    async def wait_for_task(**kwargs):
        started.set()
        await asyncio.Event().wait()

    cover.api.async_get_task = AsyncMock(side_effect=wait_for_task)
    entity = cover.entity
    entity._handle_coordinator_update()
    await started.wait()
    refresh = entity._refresh_task
    entity._handle_coordinator_update()
    assert entity._refresh_task is refresh
    await entity.async_will_remove_from_hass()
    assert refresh.cancelled()
    cover.api.async_get_task.assert_awaited_once()
    entity.async_write_ha_state.assert_not_called()
