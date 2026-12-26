"""Tests for Jupiter 2 client login and connection."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from custom_components.elegoo_printer.jupiter2.client import Jupiter2Client
from custom_components.elegoo_printer.sdcp.exceptions import (
    ElegooPrinterConnectionError,
    ElegooPrinterNotConnectedError,
)
from custom_components.elegoo_printer.sdcp.models.enums import TransportType
from custom_components.elegoo_printer.sdcp.models.printer import Printer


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
    async def test_login_failure_code_not_200(self):
        fake_http = _make_fake_http_client(
            login_response={"code": 400, "msg": "IP already bound by 192.168.1.34"}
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
        assert client.api_key is None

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
