"""On-demand Jupiter 2 chamber snapshots."""

from __future__ import annotations

import asyncio
import shlex
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components import camera
from homeassistant.exceptions import HomeAssistantError

from custom_components.elegoo_printer import camera as printer_camera
from custom_components.elegoo_printer import image
from custom_components.elegoo_printer.const import (
    CONF_CAMERA_ENABLED,
    CONF_RTSP_TRANSPORT,
    DOMAIN,
)
from custom_components.elegoo_printer.definitions import PRINTER_FFMPEG_CAMERAS
from custom_components.elegoo_printer.jupiter2.client import Jupiter2Client
from custom_components.elegoo_printer.jupiter2.const import (
    JUPITER_ROUTE_LIVE_CAMERA,
    JUPITER_SNAPSHOT_ELEMENT,
)
from custom_components.elegoo_printer.sdcp.models.enums import (
    ProtocolVersion,
    TransportType,
)


@pytest.fixture
def entry(monkeypatch):
    """Set up a Jupiter 2 with its own camera and a stable machine ID."""
    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.generate_unique_id.side_effect = lambda key: f"jupiter_{key}"
    entry = coordinator.config_entry
    entry.entry_id = None
    entry.data = {CONF_CAMERA_ENABLED: True}
    entry.options = {}
    entry.runtime_data.coordinator = coordinator
    entry.runtime_data.api.printer.protocol_version = ProtocolVersion.V1
    entry.runtime_data.api.printer.transport_type = TransportType.JUPITER_HTTP
    entry.runtime_data.api.client = Jupiter2Client("192.0.2.1")
    monkeypatch.setattr("homeassistant.components.image.get_async_client", MagicMock())
    return entry


@pytest.fixture
async def snapshot(hass, entry, monkeypatch):
    """Load the image platform and connect a camera with a renamed entity ID."""
    registry = MagicMock()
    registry.async_get_entity_id.return_value = "camera.workshop"
    monkeypatch.setattr(image.er, "async_get", lambda hass: registry)
    client = entry.runtime_data.api.client
    client._http = MagicMock()
    client._is_connected = True
    client.api_key = "test-key"
    client._request = AsyncMock(return_value={"success": True})
    await client.refresh_status()
    client._request.reset_mock()
    client._request.return_value = {
        "success": True,
        "rtsp_url": "rtsp://192.0.2.1:8554/workshop",
    }
    client.set_printer_video_stream = AsyncMock()
    live = printer_camera.ElegooStreamCamera(
        hass, entry.runtime_data.coordinator, PRINTER_FFMPEG_CAMERAS[0]
    )
    live.hass = hass
    live.entity_id = "camera.workshop"
    resolve = MagicMock(return_value=live)
    monkeypatch.setattr(camera, "get_camera_from_entity_id", resolve)
    grab = AsyncMock(return_value=b"first frame")
    monkeypatch.setattr(printer_camera, "async_get_image", grab)
    add = MagicMock()
    await image.async_setup_entry(hass, entry, add)
    (entity,) = add.call_args_list[0].args[0]
    assert isinstance(entity, image.ChamberSnapshot)
    assert not add.call_args_list[0].kwargs.get("update_before_add", False)
    entity.hass = hass
    entity.entity_id = "image.workshop_chamber_snapshot"
    return SimpleNamespace(
        entity=entity,
        registry=registry,
        resolve=resolve,
        live=live,
        grab=grab,
        client=client,
    )


async def test_snapshot_is_idle_until_requested(snapshot):
    """Setup and requests for the existing thumbnail never start a stream."""
    entity = snapshot.entity
    assert entity.name == "Chamber Snapshot"
    assert entity.unique_id == "jupiter_chamber_snapshot"
    assert entity.entity_registry_enabled_default
    assert (
        entity.extra_state_attributes["custom_ui_more_info"] == JUPITER_SNAPSHOT_ELEMENT
    )
    assert not entity.should_poll
    assert entity.entity_picture is None
    assert entity.state is None
    assert await entity.async_image() is None
    snapshot.resolve.assert_not_called()
    snapshot.client._request.assert_not_awaited()
    snapshot.grab.assert_not_awaited()


async def test_explicit_refresh_replaces_still_and_tracks_camera_rename(snapshot, hass):
    """Only explicit updates replace the frame and change the image timestamp."""
    entity = snapshot.entity
    await entity.async_update()
    snapshot.registry.async_get_entity_id.assert_called_once_with(
        "camera", DOMAIN, snapshot.live.unique_id
    )
    snapshot.resolve.assert_called_once_with(hass, "camera.workshop")
    assert entity.content_type == "image/jpeg"
    assert entity.entity_id in entity.entity_picture
    first = entity.state
    assert first is not None
    snapshot.grab.return_value = b"second frame"
    assert await entity.async_image() == b"first frame"
    assert await entity.async_image() == b"first frame"
    snapshot.grab.assert_awaited_once()
    snapshot.registry.async_get_entity_id.return_value = "camera.renamed"
    await entity.async_update()
    snapshot.resolve.assert_called_with(hass, "camera.renamed")
    assert entity.state != first
    assert await entity.async_image() == b"second frame"
    assert snapshot.grab.await_count == 2


async def test_snapshot_preserves_full_resolution_jpeg(snapshot):
    """Use high JPEG quality without scaling or re-encoding the FFmpeg result."""
    await snapshot.entity.async_update()
    options = snapshot.grab.await_args.kwargs
    assert shlex.split(options["extra_cmd"]) == ["-qmin", "1", "-q:v", "1"]
    assert "width" not in options
    assert "height" not in options
    assert snapshot.entity.content_type == "image/jpeg"
    assert await snapshot.entity.async_image() is snapshot.grab.return_value


@pytest.mark.parametrize(
    ("data", "options", "expected"),
    [
        ({}, {}, "tcp"),
        ({CONF_RTSP_TRANSPORT: "udp"}, {}, "udp"),
        ({CONF_RTSP_TRANSPORT: "udp"}, {CONF_RTSP_TRANSPORT: "tcp"}, "tcp"),
        ({CONF_RTSP_TRANSPORT: "tcp"}, {CONF_RTSP_TRANSPORT: "udp"}, "udp"),
    ],
)
async def test_snapshot_transport(snapshot, entry, data, options, expected):
    """FFmpeg must get the chosen transport before its RTSP input."""
    entry.data.update(data)
    entry.options.update(options)
    await snapshot.entity.async_update()
    snapshot.client._request.assert_awaited_once_with(
        "GET", JUPITER_ROUTE_LIVE_CAMERA, auth=True
    )
    source = snapshot.grab.await_args.kwargs["input_source"]
    assert shlex.split(source) == [
        "-rtsp_transport",
        expected,
        "-i",
        snapshot.client._request.return_value["rtsp_url"],
    ]
    snapshot.client.set_printer_video_stream.assert_awaited_once_with(enable=False)
    assert snapshot.live._transient_viewers == 0


@pytest.mark.parametrize(
    ("data", "options", "expected"),
    [
        ({}, {}, "udp"),
        ({CONF_RTSP_TRANSPORT: "tcp"}, {}, "tcp"),
        ({CONF_RTSP_TRANSPORT: "udp"}, {CONF_RTSP_TRANSPORT: "tcp"}, "tcp"),
        ({CONF_RTSP_TRANSPORT: "tcp"}, {CONF_RTSP_TRANSPORT: "udp"}, "udp"),
        ({CONF_RTSP_TRANSPORT: "tcp"}, {CONF_CAMERA_ENABLED: True}, "tcp"),
    ],
)
async def test_live_camera_uses_saved_transport(  # noqa: PLR0913
    hass, entry, monkeypatch, data, options, expected
):
    """A camera created after reload passes the saved selection to FFmpeg."""
    entry.data.update(data)
    entry.options.update(options)
    live = printer_camera.ElegooStreamCamera(
        hass, entry.runtime_data.coordinator, PRINTER_FFMPEG_CAMERAS[0]
    )
    live.hass = hass
    live.entity_id = "camera.workshop"
    live._ensure_stream_enabled = AsyncMock()
    live._get_stream_url = AsyncMock(return_value="rtsp://192.0.2.1:8554/workshop")
    live._disable_stream = AsyncMock()
    hass.data[printer_camera.DOMAIN] = SimpleNamespace(
        binary="ffmpeg", ffmpeg_stream_content_type="multipart/x-mixed-replace"
    )
    process = MagicMock()
    process.open_camera = AsyncMock()
    process.get_reader = AsyncMock()
    process.close = AsyncMock()
    monkeypatch.setattr(
        printer_camera, "ElegooCameraMjpeg", MagicMock(return_value=process)
    )
    monkeypatch.setattr(printer_camera, "async_aiohttp_proxy_stream", AsyncMock())

    await live.handle_async_mjpeg_stream(MagicMock())

    process.open_camera.assert_awaited_once_with(
        live._get_stream_url.return_value,
        extra_cmd=f"-rtsp_transport {expected} -fflags nobuffer -err_detect ignore_err",
    )


async def test_snapshot_leaves_live_viewer_running(snapshot):
    """Releasing a still capture must leave an existing live viewer alone."""
    snapshot.live._active_mjpeg_streams = 1
    await snapshot.entity.async_update()
    assert await snapshot.entity.async_image() == b"first frame"
    snapshot.client.set_printer_video_stream.assert_not_awaited()
    assert snapshot.live._transient_viewers == 0


async def test_failed_capture_then_retry(snapshot):
    """An unavailable camera cannot return an old frame as a successful refresh."""
    entity = snapshot.entity
    await entity.async_update()
    snapshot.resolve.side_effect = HomeAssistantError("Camera unavailable")
    await entity.async_update()
    assert await entity.async_image() is None
    assert entity.entity_picture is None
    assert entity.state is None
    snapshot.resolve.side_effect = None
    snapshot.grab.return_value = b"new"
    await entity.async_update()
    assert await entity.async_image() == b"new"


async def test_read_during_capture_waits_for_new_frame(snapshot):
    """A simultaneous image request sees the completed frame."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def capture(*args, **kwargs):
        started.set()
        await release.wait()
        return b"new"

    await snapshot.entity.async_update()
    snapshot.grab.side_effect = capture
    update = asyncio.create_task(snapshot.entity.async_update())
    await asyncio.wait_for(started.wait(), timeout=2)
    read = asyncio.create_task(snapshot.entity.async_image())
    await asyncio.sleep(0)
    release.set()
    await update
    assert await read == b"new"


async def test_snapshot_respects_disabled_camera(hass, entry, snapshot):
    """A disabled or missing live camera must not be accessed."""
    entry.data[CONF_CAMERA_ENABLED] = False
    entity = image.ChamberSnapshot(hass, entry.runtime_data.coordinator)
    assert not entity.entity_registry_enabled_default
    snapshot.registry.async_get_entity_id.return_value = None
    await snapshot.entity.async_update()
    assert await snapshot.entity.async_image() is None
    snapshot.resolve.assert_not_called()


async def test_other_v1_printers_skip_snapshots(hass, entry):
    """V1 MQTT printers have no chamber snapshot."""
    entry.runtime_data.api.printer.transport_type = TransportType.MQTT
    add = MagicMock()
    await image.async_setup_entry(hass, entry, add)
    add.assert_not_called()
