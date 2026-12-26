"""Tests for Jupiter 2 client login and connection."""

from __future__ import annotations

import asyncio
import base64
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from PIL import Image as PillowImage

from custom_components.elegoo_printer import async_unload_entry
from custom_components.elegoo_printer.api import ElegooPrinterApiClient
from custom_components.elegoo_printer.jupiter2.client import Jupiter2Client
from custom_components.elegoo_printer.jupiter2.models import JupiterStatusMapper
from custom_components.elegoo_printer.sdcp.exceptions import (
    ElegooPrinterConnectionError,
    ElegooPrinterNotConnectedError,
)
from custom_components.elegoo_printer.sdcp.models.enums import (
    PrinterType,
    TransportType,
)
from custom_components.elegoo_printer.sdcp.models.printer import Printer
from custom_components.elegoo_printer.websocket.server.proxy import ElegooPrinterServer


def _make_printer() -> Printer:
    """Create a test printer for Jupiter 2."""
    printer = Printer()
    printer.name = "Test Jupiter 2"
    printer.model = "Jupiter 2"
    printer.ip_address = "192.168.1.100"
    printer.id = "test-id"
    printer.transport_type = TransportType.JUPITER_HTTP
    return printer


def _make_fake_http_client(
    login_response: dict | None = None,
    info_response: dict | None = None,
    status_response: dict | None = None,
) -> MagicMock:
    """Create a fake httpx AsyncClient with scripted responses."""
    client = MagicMock()

    def _request_side_effect(method, path, **kwargs):
        if path == "/login":
            body = login_response or {"code": 200, "api_key": "test-key-123"}
        elif path == "/info":
            body = info_response or {"success": True, "id": "test-id", "name": "Test"}
        elif path == "/status":
            body = status_response or {
                "success": True,
                "status": {"CurrentStatus": 0, "PrintInfo": {"Status": 0}},
            }
        elif path == "/logout":
            body = {"success": True}
        else:
            body = {"success": True}

        response = MagicMock()
        response.status_code = 200
        response.json.return_value = body
        return response

    client.request = AsyncMock(side_effect=_request_side_effect)
    client.aclose = AsyncMock()
    return client


@pytest.fixture
async def connected_client():
    """Create a connected Jupiter session with state that teardown must clear."""
    http = _make_fake_http_client()
    client = Jupiter2Client(
        "192.0.2.1", client_factory=lambda **kwargs: http, printer=_make_printer()
    )
    await client.connect_printer(client.printer)
    client.client_ip = "192.0.2.2"
    client._info = {"name": "Test"}
    client._status = {"CurrentStatus": 0}
    client._consecutive_failures = 2
    http.request.reset_mock()
    return client, http


def _assert_session_cleared(client):
    """Session state cannot survive disconnect or cancellation."""
    assert not client.is_connected
    assert not client._is_connected
    assert client._http is None
    assert client.api_key is None
    assert client.client_ip is None
    assert client._info == {}
    assert client._status == {}
    assert client._consecutive_failures == 0


@pytest.mark.parametrize("failure", ["offline", "timeout", "http_error", "bad_json"])
async def test_failed_logout_does_not_block_unload(
    connected_client, hass, monkeypatch, failure
):
    """Real unload completes when logout cannot reach or parse the printer."""
    client, http = connected_client
    if failure == "offline":
        http.request.side_effect = httpx.ConnectError("Printer switched off")
    elif failure == "timeout":
        http.request.side_effect = httpx.ReadTimeout("Logout reply lost")
    else:
        response = MagicMock(status_code=500 if failure == "http_error" else 200)
        response.json.side_effect = ValueError("Invalid JSON")
        http.request.side_effect = None
        http.request.return_value = response
    api = object.__new__(ElegooPrinterApiClient)
    api.client = client
    api.printer = client.printer
    api.server = None
    api.mqtt_broker = None
    api.elegoo_stop_mqtt_broker = AsyncMock(wraps=api.elegoo_stop_mqtt_broker)
    entry = SimpleNamespace(runtime_data=SimpleNamespace(api=api))
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    monkeypatch.setattr(
        ElegooPrinterServer, "is_printer_registered", MagicMock(return_value=False)
    )

    assert await async_unload_entry(hass, entry)

    _assert_session_cleared(client)
    http.request.assert_awaited_once()
    assert http.request.await_args.args == ("POST", "/logout")
    http.aclose.assert_awaited_once()
    api.elegoo_stop_mqtt_broker.assert_awaited_once()
    await client.disconnect()
    http.request.assert_awaited_once()
    http.aclose.assert_awaited_once()


async def test_cancelled_logout_still_closes_client(connected_client):
    """Cancellation propagates after local session cleanup completes."""
    client, http = connected_client
    started = asyncio.Event()

    async def blocked_logout(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    http.request.side_effect = blocked_logout
    disconnect = asyncio.create_task(client.disconnect())
    await started.wait()
    disconnect.cancel()
    with pytest.raises(asyncio.CancelledError):
        await disconnect
    _assert_session_cleared(client)
    http.aclose.assert_awaited_once()


async def test_disconnect_clears_state_without_http_client(connected_client):
    """An already-closed HTTP client must not leave session data behind."""
    client, http = connected_client
    client._http = None
    await client.disconnect()
    _assert_session_cleared(client)
    http.request.assert_not_awaited()
    http.aclose.assert_not_awaited()


async def test_disconnect_tolerates_http_close_failure(connected_client):
    """A transport close error leaves the client fully disconnected."""
    client, http = connected_client
    http.aclose.side_effect = httpx.CloseError("Socket already gone")
    await client.disconnect()
    _assert_session_cleared(client)
    http.aclose.assert_awaited_once()


async def test_history_thumbnail_decodes_through_shared_api():
    """History JPEGs are decoded locally with the correct bytes and MIME type."""
    buffer = BytesIO()
    PillowImage.new("RGB", (116, 116), color="blue").save(buffer, format="JPEG")
    jpeg = buffer.getvalue()
    encoded = base64.b64encode(jpeg).decode("ascii")
    client = Jupiter2Client("192.0.2.1")
    client._http = MagicMock()
    client._is_connected = True
    client.api_key = "test-key"
    client.get_print_history = AsyncMock(
        return_value=[
            {
                "uuid": "history-task",
                "name": "model.goo",
                "start_time": 1700000000,
                "state_id": 1,
                "time": 600,
                "layer": 120,
                "volume": 2500,
                "image_b64": encoded,
            }
        ]
    )
    history = await client.async_get_printer_historical_tasks()
    task = history["history-task"]
    assert task.thumbnail == f"data:image/jpeg;base64,{encoded}"
    client.printer_data.status = JupiterStatusMapper.map_status(
        {},
        {"status": {"PrintInfo": {"Status": 14, "Filename": "model.goo"}}},
        PrinterType.RESIN,
    )
    api = object.__new__(ElegooPrinterApiClient)
    api.client = client
    api._fetch_thumbnail_from_url = AsyncMock()
    assert await api.async_get_task(include_last_task=False) is task
    image = await api.async_get_thumbnail_image()
    assert image is not None
    assert image.get_bytes() == jpeg
    assert image.get_content_type() == "image/jpeg"
    assert image.get_last_update_time() == task.begin_time
    assert task.slice_information.volume == 2500
    assert task.slice_information.total_layer_numbers == 120
    assert task.end_time.timestamp() == 1700000600
    api._fetch_thumbnail_from_url.assert_not_awaited()


@pytest.fixture
def current_print_client():
    """Create a live print with a synthetic ID and authenticated history access."""
    client = Jupiter2Client("192.0.2.1")
    client._http = MagicMock()
    client._is_connected = True
    client.api_key = "test-key"
    client.printer_data.status = JupiterStatusMapper.map_status(
        {},
        {"status": {"PrintInfo": {"Status": 14, "Filename": "/model.goo"}}},
        PrinterType.RESIN,
    )
    client.get_print_history = AsyncMock(return_value=[])
    return client


@pytest.mark.parametrize("reverse", [False, True])
async def test_current_print_matches_newest_active_history(
    current_print_client, reverse
):
    """Repeated filenames are matched by state and timestamp, not response order."""
    client = current_print_client
    records = [
        {"uuid": "unknown-time", "name": "model.goo", "state_id": 1},
        {"uuid": "old-active", "name": "model.goo", "state_id": 1, "start_time": 1000},
        {"uuid": "current", "name": "model.goo", "state_id": 1, "start_time": 2000},
        {"uuid": "completed", "name": "model.goo", "state_id": 0, "start_time": 3000},
        {"uuid": "other-file", "name": "other.goo", "state_id": 1, "start_time": 4000},
    ]
    client.get_print_history.return_value = (
        list(reversed(records)) if reverse else records
    )
    for _ in range(2):
        history = await client.async_get_printer_historical_tasks()
        current = await client.async_get_printer_current_task()
        assert current is history["current"]
        assert current.task_id == "current"
        assert len(history) == 5


async def test_synthetic_task_is_replaced_when_history_arrives(current_print_client):
    """A fallback cached before history must not hide later detailed history."""
    client = current_print_client
    fallback = await client.async_get_printer_current_task()
    assert fallback.task_id.startswith("jupiter2_")
    client.get_print_history.return_value = [
        {"uuid": "real-id", "name": "model.goo", "state_id": 1, "start_time": 2000}
    ]
    await client.async_get_printer_historical_tasks()
    current = await client.async_get_printer_current_task()
    assert current.task_id == "real-id"
    assert current.begin_time.timestamp() == 2000
    assert fallback.task_id not in client.printer_data.print_history


@pytest.mark.parametrize(
    "record",
    [
        {"uuid": "old", "name": "model.goo", "state_id": 0},
        {"uuid": "other", "name": "another.goo", "state_id": 1},
    ],
)
async def test_unmatched_history_preserves_synthetic_fallback(
    current_print_client, record
):
    """A new print does not inherit a previous run's thumbnail or timestamp."""
    client = current_print_client
    client.get_print_history.return_value = [{**record, "start_time": 1000}]
    await client.async_get_printer_historical_tasks()
    current = await client.async_get_printer_current_task()
    assert current.task_id == client.printer_data.status.print_info.task_id
    assert current.begin_time is None
    assert current.thumbnail is None
    assert await client.async_get_printer_current_task() is current


async def test_finished_print_uses_latest_finished_history(current_print_client):
    """A completed job retains the newest matching history details."""
    client = current_print_client
    from custom_components.elegoo_printer.sdcp.models.enums import ElegooPrintStatus

    client.printer_data.status.print_info.status = ElegooPrintStatus.COMPLETE
    client.get_print_history.return_value = [
        {"uuid": "old", "name": "model.goo", "state_id": 0, "start_time": 1000},
        {"uuid": "latest", "name": "model.goo", "state_id": 0, "start_time": 2000},
        {"uuid": "active", "name": "model.goo", "state_id": 1, "start_time": 3000},
    ]
    await client.async_get_printer_historical_tasks()
    assert (await client.async_get_printer_current_task()).task_id == "latest"


async def test_no_current_filename_does_not_select_history(current_print_client):
    """An idle printer with no current filename has no current task."""
    client = current_print_client
    client.printer_data.status.print_info.filename = None
    assert await client.async_get_printer_current_task() is None


@pytest.mark.parametrize("image_data", [{}, {"image_b64": None}, {"image_b64": ""}])
async def test_history_without_thumbnail_has_no_data_url(image_data):
    """Missing images stay absent rather than becoming empty embedded images."""
    client = Jupiter2Client("192.0.2.1")
    client._http = MagicMock()
    client._is_connected = True
    client.api_key = "test-key"
    client.get_print_history = AsyncMock(return_value=[{"uuid": "task", **image_data}])
    history = await client.async_get_printer_historical_tasks()
    assert history["task"].thumbnail is None


class TestJupiter2ClientLogin:
    """Test the login flow."""

    @pytest.mark.asyncio
    async def test_login_success(self):
        fake_http = _make_fake_http_client()
        printer = _make_printer()
        client = Jupiter2Client(
            "192.168.1.100",
            printer=printer,
            client_factory=lambda **kwargs: fake_http,
        )

        connected = await client.connect_printer(printer)
        assert connected is True
        assert client.is_connected is True
        assert client.api_key == "test-key-123"

    @pytest.mark.asyncio
    async def test_login_refusal_keeps_status_available(self, hass, entry):
        """A competing binding permits setup and coordinator polling."""
        fake_http = _make_fake_http_client(
            login_response={"code": 400, "msg": "IP already bound by 192.168.1.34"}
        )
        printer = _make_printer()
        client = Jupiter2Client(
            "192.168.1.100",
            printer=printer,
            client_factory=lambda **kwargs: fake_http,
        )

        assert await client.connect_printer(printer)
        assert client.is_connected is True
        assert client.api_key is None
        assert client.client_ip is None
        fake_http.aclose.assert_not_awaited()

        from custom_components.elegoo_printer.coordinator import (
            ElegooDataUpdateCoordinator,
        )

        api = object.__new__(ElegooPrinterApiClient)
        api.client = client
        api.printer = printer
        api._proxy_server_enabled = False
        api.printer_data = client.printer_data
        api._logger = MagicMock()
        api.async_get_firmware_update_info = AsyncMock(return_value=None)
        entry.runtime_data.api = api
        entry.options = {}
        entry.async_on_unload = MagicMock()
        entry.pref_disable_polling = False
        coordinator = ElegooDataUpdateCoordinator(hass, entry=entry)
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        assert coordinator.data.status is not None
        paths = [call.args[1] for call in fake_http.request.await_args_list]
        assert paths.count("/login") == 1
        assert paths.count("/info") >= 2
        assert paths.count("/status") >= 2
        assert "/api/space" not in paths
        for call in fake_http.request.await_args_list:
            if call.args[1] in {"/info", "/status"}:
                assert "x-api-key" not in call.kwargs["headers"]
        await client.disconnect()
        assert not client.is_connected
        assert "/logout" not in [
            call.args[1] for call in fake_http.request.await_args_list
        ]
        fake_http.aclose.assert_awaited_once()

    @pytest.mark.parametrize("failed_path", ["/info", "/status"])
    async def test_refused_login_requires_working_status_endpoints(self, failed_path):
        """Refused login cannot mask an unreachable or invalid status endpoint."""
        http = _make_fake_http_client(login_response={"code": 400, "msg": "Bound"})
        original = http.request.side_effect

        def respond(method, path, **kwargs):
            if path == failed_path:
                raise httpx.ConnectError("Offline")
            return original(method, path, **kwargs)

        http.request.side_effect = respond
        printer = _make_printer()
        client = Jupiter2Client(printer.ip_address, client_factory=lambda **kw: http)
        with pytest.raises(ElegooPrinterConnectionError):
            await client.connect_printer(printer)
        assert not client.is_connected
        assert client.api_key is None
        http.aclose.assert_awaited_once()

    async def test_authentication_recovers_without_interrupting_status(self):
        """Refusal preserves polling, and a later operation can acquire the binding."""
        login = {"code": 400, "msg": "Bound"}
        http = _make_fake_http_client(login_response=login)
        printer = _make_printer()
        client = Jupiter2Client(printer.ip_address, client_factory=lambda **kw: http)
        assert await client.connect_printer(printer)
        with pytest.raises(ElegooPrinterConnectionError, match="Bound"):
            await client.print_pause()
        assert client.is_connected
        assert "/api/print/pause" not in [
            call.args[1] for call in http.request.await_args_list
        ]
        await client.refresh_status()
        login.update(code=200, api_key="recovered-key")
        await client.print_pause()
        call = http.request.await_args
        assert call.args[1] == "/api/print/pause"
        assert call.kwargs["headers"]["x-api-key"] == "recovered-key"
        assert client.is_connected
        http.aclose.assert_not_awaited()

    async def test_status_only_connection_drops_after_network_failures(self):
        """Unauthenticated access has the same outage detection and reconnect path."""
        http = _make_fake_http_client(login_response={"code": 400, "msg": "Bound"})
        printer = _make_printer()
        client = Jupiter2Client(printer.ip_address, client_factory=lambda **kw: http)
        assert await client.connect_printer(printer)
        original = http.request.side_effect
        http.request.side_effect = httpx.ConnectError("Offline")
        for _ in range(3):
            with pytest.raises(ElegooPrinterConnectionError):
                await client.refresh_status()
        assert not client.is_connected
        http.request.side_effect = original
        assert await client.connect_printer(printer)
        assert client.is_connected
        assert client.api_key is None
        assert "/logout" not in [call.args[1] for call in http.request.await_args_list]

    @pytest.mark.asyncio
    async def test_login_failure_no_api_key(self):
        fake_http = _make_fake_http_client(
            login_response={"code": 200}  # success code but no api_key field
        )
        printer = _make_printer()
        client = Jupiter2Client(
            "192.168.1.100",
            printer=printer,
            client_factory=lambda **kwargs: fake_http,
        )

        with pytest.raises(ElegooPrinterConnectionError):
            await client.connect_printer(printer)
        assert client.is_connected is False

    @pytest.mark.asyncio
    async def test_login_network_error(self):
        fake_http = MagicMock()
        fake_http.request = AsyncMock(side_effect=httpx.ConnectError("refused"))
        fake_http.aclose = AsyncMock()
        printer = _make_printer()
        client = Jupiter2Client(
            "192.168.1.100",
            printer=printer,
            client_factory=lambda **kwargs: fake_http,
        )

        with pytest.raises(ElegooPrinterConnectionError):
            await client.connect_printer(printer)
        assert client.is_connected is False

    @pytest.mark.asyncio
    async def test_disconnect_clears_session(self):
        fake_http = _make_fake_http_client()
        printer = _make_printer()
        client = Jupiter2Client(
            "192.168.1.100",
            printer=printer,
            client_factory=lambda **kwargs: fake_http,
        )

        await client.connect_printer(printer)
        assert client.is_connected is True

        await client.disconnect()
        assert client.is_connected is False
        assert client.api_key is None

    @pytest.mark.asyncio
    async def test_status_poll_updates_printer_data(self):
        fake_http = _make_fake_http_client(
            info_response={
                "success": True,
                "id": "test-id",
                "name": "Test",
                "firmwareVersion": "2.0.0",
                "camera": True,
            },
            status_response={
                "success": True,
                "status": {
                    "CurrentStatus": 1,
                    "PrintInfo": {
                        "Status": 14,  # Exposure = PRINTING
                        "Filename": "test.ctb",
                        "CurrentLayer": 10,
                        "TotalLayer": 100,
                        "CurrentTicks": 600,
                        "LeftTicks": 3600,
                    },
                },
            },
        )
        printer = _make_printer()
        client = Jupiter2Client(
            "192.168.1.100",
            printer=printer,
            client_factory=lambda **kwargs: fake_http,
        )

        await client.connect_printer(printer)
        data = await client.get_printer_status()

        assert data.status is not None
        from custom_components.elegoo_printer.sdcp.models.enums import (
            ElegooMachineStatus,
        )

        assert data.status.current_status == ElegooMachineStatus.PRINTING
        assert data.status.print_info.filename == "test.ctb"
        assert data.status.print_info.current_layer == 10
        assert data.status.print_info.total_layers == 100
        # Ticks converted to ms
        assert data.status.print_info.current_ticks == 600 * 1000
        assert data.status.print_info.remaining_ticks == 3600 * 1000

    @pytest.mark.asyncio
    async def test_print_start_sends_correct_body(self):
        fake_http = _make_fake_http_client()
        printer = _make_printer()
        client = Jupiter2Client(
            "192.168.1.100",
            printer=printer,
            client_factory=lambda **kwargs: fake_http,
        )
        await client.connect_printer(printer)

        await client.print_start("test.ctb")

        # Verify the last request was to /api/print/start
        last_call = fake_http.request.call_args
        assert last_call[0][1] == "/api/print/start"
        # Verify form data (passed as data= kwarg to httpx)
        data = last_call.kwargs.get("data")
        assert data is not None
        assert data["file_path"] == "/test.ctb"
        assert data["overwrite"] == "false"
        assert data["type"] == "local"
        # Verify auth header
        headers = last_call.kwargs.get("headers", {})
        assert headers.get("x-api-key") == "test-key-123"

    @pytest.mark.asyncio
    async def test_print_pause_sends_correct_body(self):
        fake_http = _make_fake_http_client()
        printer = _make_printer()
        client = Jupiter2Client(
            "192.168.1.100",
            printer=printer,
            client_factory=lambda **kwargs: fake_http,
        )
        await client.connect_printer(printer)

        await client.print_pause()

        last_call = fake_http.request.call_args
        assert last_call[0][1] == "/api/print/pause"
        data = last_call.kwargs.get("data")
        assert data is not None
        assert data["pause"] == "true"

    @pytest.mark.asyncio
    async def test_print_resume_sends_correct_body(self):
        fake_http = _make_fake_http_client()
        printer = _make_printer()
        client = Jupiter2Client(
            "192.168.1.100",
            printer=printer,
            client_factory=lambda **kwargs: fake_http,
        )
        await client.connect_printer(printer)

        await client.print_resume()

        last_call = fake_http.request.call_args
        assert last_call[0][1] == "/api/print/pause"
        data = last_call.kwargs.get("data")
        assert data is not None
        assert data["pause"] == "false"

    @pytest.mark.asyncio
    async def test_print_stop(self):
        fake_http = _make_fake_http_client()
        printer = _make_printer()
        client = Jupiter2Client(
            "192.168.1.100",
            printer=printer,
            client_factory=lambda **kwargs: fake_http,
        )
        await client.connect_printer(printer)

        await client.print_stop()

        last_call = fake_http.request.call_args
        assert last_call[0][1] == "/api/print/stop"

    @pytest.mark.asyncio
    async def test_request_when_not_connected_raises(self):
        printer = _make_printer()
        client = Jupiter2Client(
            "192.168.1.100",
            printer=printer,
            client_factory=lambda **kwargs: _make_fake_http_client(),
        )

        with pytest.raises(ElegooPrinterNotConnectedError):
            await client.print_start("test.ctb")

    @pytest.mark.asyncio
    async def test_three_consecutive_failures_drop_session(self):
        """After 3 consecutive status failures, the session is dropped."""
        # Make every request after login fail
        fake_http = _make_fake_http_client()
        # Override to always fail on /info and /status
        original_request = fake_http.request

        async def _failing_request(method, path, **kwargs):
            if path == "/login":
                response = MagicMock()
                response.status_code = 200
                response.json.return_value = {"code": 200, "api_key": "key"}
                return response
            raise httpx.ConnectError("printer gone")

        fake_http.request = _failing_request
        printer = _make_printer()
        client = Jupiter2Client(
            "192.168.1.100",
            printer=printer,
            client_factory=lambda **kwargs: fake_http,
        )
        await client.connect_printer(printer)
        assert client.is_connected is True

        # 3 failures (refresh_status calls /info and /status in parallel;
        # each failure counts once)
        for _ in range(3):
            with pytest.raises(ElegooPrinterConnectionError):
                await client.refresh_status()

        # Session should be dropped
        assert client.is_connected is False
        assert client.api_key is None
