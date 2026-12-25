"""
Jupiter 2 ("Elegoo5") printer discovery.

The Jupiter 2 has no broadcast discovery mechanism: the slicers (Lychee,
SatelLite) ask the user for the IP and then probe it over HTTP. We do the
same: a single authenticated-free GET /info on port 8080 tells us whether an
Elegoo5 printer is answering there, and the response carries the identity
we register with.
"""

from __future__ import annotations

import json
import urllib.request
from typing import TYPE_CHECKING, Any

from .const import (
    JUPITER_HTTP_PORT,
    JUPITER_ROUTE_INFO,
    JUPITER_STATUS_TIMEOUT,
    LOGGER,
)

if TYPE_CHECKING:
    from custom_components.elegoo_printer.sdcp.models.printer import Printer


class JupiterDiscovery:
    """Discovery service for Jupiter 2 printers (directed probe)."""

    @staticmethod
    def _fetch_info(ip: str, timeout: float) -> dict[str, Any] | None:
        """
        GET /info on the printer's HTTP port.

        Blocking: this is meant to run in an executor. Returns the parsed
        response body, or None when nothing that answers like a Jupiter 2 is
        at that address.
        """
        url = f"http://{ip}:{JUPITER_HTTP_PORT}{JUPITER_ROUTE_INFO}"
        try:
            with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310
                body = json.loads(response.read().decode("utf-8"))
        except (OSError, json.JSONDecodeError, ValueError) as err:
            LOGGER.debug("Jupiter 2 probe at %s failed: %r", ip, err)
            return None
        if not isinstance(body, dict) or not body.get("success"):
            return None
        return body

    @classmethod
    def discover(
        cls, ip: str, *, timeout: float = JUPITER_STATUS_TIMEOUT
    ) -> Printer | None:
        """
        Probe one address for a Jupiter 2 printer.

        Arguments:
            ip: The address to probe.
            timeout: Per-request timeout in seconds.

        Returns:
            A Printer configured for the Jupiter HTTP transport, or None.

        """
        info = cls._fetch_info(ip, timeout)
        if info is None:
            return None

        from custom_components.elegoo_printer.sdcp.models.enums import (  # noqa: PLC0415
            PrinterType,
            ProtocolVersion,
            TransportType,
        )
        from custom_components.elegoo_printer.sdcp.models.printer import (  # noqa: PLC0415
            Printer,
        )

        from .const import JUPITER2_MODEL  # noqa: PLC0415

        printer = Printer()
        printer.name = info.get("name") or "Jupiter 2"
        printer.model = JUPITER2_MODEL
        printer.ip_address = ip
        printer.id = str(info.get("id") or "")
        # The id is the unique device address for this printer.
        printer.connection = printer.id
        printer.protocol_version = ProtocolVersion.V1
        printer.transport_type = TransportType.JUPITER_HTTP
        printer.printer_type = PrinterType.RESIN
        printer.brand = "ELEGOO"
        printer.camera_enabled = bool(info.get("camera"))
        # No embedded broker or proxy: the printer serves HTTP itself.
        printer.mqtt_broker_enabled = False
        printer.proxy_enabled = False
        if firmware := info.get("firmware"):
            printer.firmware = str(firmware)
        LOGGER.info(
            "Found Jupiter 2 printer at %s: %s (id=%s, camera=%s)",
            ip,
            printer.name,
            printer.id,
            printer.camera_enabled,
        )
        return printer

    @classmethod
    def discover_as_printers(
        cls, ip: str, *, timeout: float = JUPITER_STATUS_TIMEOUT
    ) -> list[Printer]:
        """
        Probe one address, returning a list (empty on failure).

        The list shape matches CC2Discovery.discover_as_printers so the config
        flow's fallback chain stays uniform.
        """
        printer = cls.discover(ip, timeout=timeout)
        return [printer] if printer else []
