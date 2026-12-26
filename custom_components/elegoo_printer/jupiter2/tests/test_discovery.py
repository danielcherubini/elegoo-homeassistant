"""Tests for Jupiter 2 discovery."""

from __future__ import annotations

import json
from unittest.mock import patch

from custom_components.elegoo_printer.jupiter2.discovery import JupiterDiscovery
from custom_components.elegoo_printer.sdcp.models.enums import (
    PrinterType,
    ProtocolVersion,
    TransportType,
)


def _mock_urlopen(body: dict, status: int = 200):
    """Create a mock urlopen context manager."""

    class MockResponse:
        def __init__(self, body: dict):
            self._body = json.dumps(body).encode("utf-8")
            self.status = status

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return self._body

    return MockResponse(body)


class TestJupiterDiscovery:
    """Test Jupiter 2 discovery."""

    def test_discover_success(self):
        info = {
            "success": True,
            "id": "abc123",
            "name": "My Jupiter 2",
            "camera": True,
            "firmware": "1.0.0",
        }
        with patch(
            "urllib.request.urlopen", return_value=_mock_urlopen(info)
        ) as mock_urlopen:
            printer = JupiterDiscovery.discover("192.168.1.100")

        assert printer is not None
        assert printer.name == "My Jupiter 2"
        assert printer.model == "Jupiter 2"
        assert printer.ip_address == "192.168.1.100"
        assert printer.id == "abc123"
        assert printer.protocol_version == ProtocolVersion.V1
        assert printer.transport_type == TransportType.JUPITER_HTTP
        assert printer.printer_type == PrinterType.RESIN
        assert printer.brand == "ELEGOO"
        assert printer.camera_enabled is True
        assert printer.firmware == "1.0.0"
        # No proxy or broker
        assert printer.proxy_enabled is False
        assert printer.mqtt_broker_enabled is False
        # Verify the URL used
        mock_urlopen.assert_called_once()
        args, kwargs = mock_urlopen.call_args
        assert args[0] == "http://192.168.1.100:8080/info"

    def test_discover_no_camera(self):
        info = {"success": True, "id": "xyz", "name": "No Cam", "camera": False}
        with patch("urllib.request.urlopen", return_value=_mock_urlopen(info)):
            printer = JupiterDiscovery.discover("192.168.1.101")
        assert printer is not None
        assert printer.camera_enabled is False

    def test_discover_failure_unreachable(self):
        import socket

        with patch("urllib.request.urlopen", side_effect=socket.timeout("timed out")):
            printer = JupiterDiscovery.discover("192.168.1.102")
        assert printer is None

    def test_discover_failure_no_success_field(self):
        info = {"success": False}
        with patch("urllib.request.urlopen", return_value=_mock_urlopen(info)):
            printer = JupiterDiscovery.discover("192.168.1.103")
        assert printer is None

    def test_discover_failure_non_dict(self):
        with patch(
            "urllib.request.urlopen", side_effect=json.JSONDecodeError("bad", "", 0)
        ):
            printer = JupiterDiscovery.discover("192.168.1.104")
        assert printer is None

    def test_discover_as_printers_success(self):
        info = {"success": True, "id": "id1", "name": "Printer"}
        with patch("urllib.request.urlopen", return_value=_mock_urlopen(info)):
            printers = JupiterDiscovery.discover_as_printers("192.168.1.105")
        assert len(printers) == 1
        assert printers[0].id == "id1"

    def test_discover_as_printers_failure(self):
        import socket

        with patch("urllib.request.urlopen", side_effect=socket.timeout("timed out")):
            printers = JupiterDiscovery.discover_as_printers("192.168.1.106")
        assert printers == []
