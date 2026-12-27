"""
Tests for picking each printer's per-slot filament source (api._create_gcode_source).

A GCode proxy URL, when set, is the only source. Otherwise the G-code is read
back from the printer (CC2 and SDCP/WebSocket FDM printers), unless the option
is off.
"""

from __future__ import annotations

from types import MappingProxyType, SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from custom_components.elegoo_printer.api import _create_gcode_source
from custom_components.elegoo_printer.cc2.gcode_proxy import GCodeProxyClient
from custom_components.elegoo_printer.gcode.download import (
    CC2GCodeDownloader,
    SdcpGCodeDownloader,
)
from custom_components.elegoo_printer.sdcp.models.enums import (
    PrinterType,
    ProtocolVersion,
    TransportType,
)

PRINTER_IP = "10.0.0.9"
PROXY_HOST = "10.0.0.5"
PROXY_URL = "http://10.0.0.5:8081"


def _printer(
    protocol: ProtocolVersion = ProtocolVersion.CC2,
    printer_type: PrinterType = PrinterType.FDM,
    proxy_host: str | None = None,
) -> Any:
    transport = {
        ProtocolVersion.CC2: TransportType.CC2_MQTT,
        ProtocolVersion.V3: TransportType.WEBSOCKET,
        ProtocolVersion.V1: TransportType.MQTT,
    }[protocol]
    return SimpleNamespace(
        name="Printer",
        ip_address=PRINTER_IP,
        connection_host=proxy_host or PRINTER_IP,
        protocol_version=protocol,
        transport_type=transport,
        printer_type=printer_type,
    )


def _source(printer: Any, **config: Any) -> Any:
    return _create_gcode_source(
        MappingProxyType(config), MagicMock(), MagicMock(), printer, MagicMock()
    )


class TestProxyUrlWins:
    """A configured proxy is the only source."""

    @pytest.mark.parametrize("protocol", [ProtocolVersion.CC2, ProtocolVersion.V3])
    def test_proxy_url_set(self, protocol):
        source = _source(_printer(protocol), gcode_proxy_url=PROXY_URL)
        assert isinstance(source, GCodeProxyClient)

    @pytest.mark.parametrize("protocol", [ProtocolVersion.CC2, ProtocolVersion.V3])
    def test_proxy_url_set_with_download_off(self, protocol):
        source = _source(
            _printer(protocol),
            gcode_proxy_url=PROXY_URL,
            gcode_printer_download=False,
        )
        assert isinstance(source, GCodeProxyClient)


class TestPrinterDownload:
    """Without a proxy URL the G-code is read from the printer."""

    def test_cc2_by_default(self):
        source = _source(_printer(ProtocolVersion.CC2))
        assert isinstance(source, CC2GCodeDownloader)
        assert source._host == PRINTER_IP
        assert source._token == "123456"  # noqa: S105

    def test_cc2_uses_the_access_code_and_bypasses_the_forward_proxy(self):
        # The proxy cannot relay the CC2's /download reply, so the download
        # goes to the printer; the token is the access code, as for uploads.
        source = _source(
            _printer(ProtocolVersion.CC2, proxy_host=PROXY_HOST),
            cc2_access_code="abc123",
            gcode_printer_download=True,
        )
        assert isinstance(source, CC2GCodeDownloader)
        assert source._host == PRINTER_IP
        assert source._token == "abc123"  # noqa: S105

    def test_sdcp_fdm(self):
        source = _source(_printer(ProtocolVersion.V3))
        assert isinstance(source, SdcpGCodeDownloader)
        assert source._host == PRINTER_IP

    def test_an_empty_proxy_url_does_not_count(self):
        source = _source(_printer(ProtocolVersion.V3), gcode_proxy_url="")
        assert isinstance(source, SdcpGCodeDownloader)


class TestNoSource:
    """No source: the per-slot sensors stay empty."""

    @pytest.mark.parametrize("protocol", [ProtocolVersion.CC2, ProtocolVersion.V3])
    def test_download_off(self, protocol):
        assert _source(_printer(protocol), gcode_printer_download=False) is None

    def test_resin(self):
        printer = _printer(ProtocolVersion.V3, printer_type=PrinterType.RESIN)
        assert _source(printer) is None

    def test_sdcp_over_mqtt(self):
        assert _source(_printer(ProtocolVersion.V1)) is None
