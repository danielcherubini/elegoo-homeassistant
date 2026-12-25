"""API client for Elegoo printer."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import re
import socket
from io import BytesIO
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.httpx_client import get_async_client
from homeassistant.helpers.redact import async_redact_data
from httpx import HTTPStatusError, RequestError
from PIL import Image as PILImage
from PIL import UnidentifiedImageError

from .cc2.client import ElegooCC2Client
from .cc2.const import CC2_MQTT_DEFAULT_PASSWORD
from .cc2.gcode_proxy import GCodeProxyClient
from .const import (
    CONF_ALLOW_PRINTER_OFFLINE,
    CONF_CC2_ACCESS_CODE,
    CONF_GCODE_PROXY_URL,
    CONF_MQTT_BROKER_ENABLED,
    CONF_PROXY_ENABLED,
    FIRMWARE_SERVICE_BASE_URL,
    FIRMWARE_UPDATE_ENDPOINT,
    LOGGER,
    TCP_PROBE_TIMEOUT,
    WEBSOCKET_PORT,
)
from .gcode import printer_download_enabled
from .gcode.download import CC2GCodeDownloader, SdcpGCodeDownloader
from .gcode.store import PrintJobStore
from .jupiter2.client import Jupiter2Client
from .jupiter2.const import JUPITER_HTTP_PORT
from .mqtt.client import ElegooMQTTClient
from .mqtt.const import MQTT_BROKER_PORT, MQTT_PORT
from .mqtt.server import ElegooMQTTBroker
from .sdcp.exceptions import (
    PRINT_TRANSPORT_ERRORS,
    ElegooPrinterConnectionError,
    ElegooSDCPError,
)
from .sdcp.models.elegoo_image import ElegooImage
from .sdcp.models.enums import TransportType
from .sdcp.models.printer import Printer, PrinterData
from .sdcp.transport.discovery import async_tcp_port_is_open
from .websocket.client import ElegooPrinterClient
from .websocket.server import ElegooPrinterServer

if TYPE_CHECKING:
    from logging import Logger
    from types import MappingProxyType

    import aiohttp
    import httpx
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from custom_components.elegoo_printer.sdcp.models.file_info import PrinterFile

    from .gcode import GCodeFilamentSource
    from .sdcp.models.enums import ElegooFan
    from .sdcp.models.print_history_detail import (
        PrintHistoryDetail,
    )


def _sanitize_url_for_log(url: str) -> str:
    """Return a copy of URL with userinfo removed, safe for logs."""
    parts = urlsplit(url.strip())
    netloc = parts.netloc
    if "@" in netloc:
        netloc = netloc.rpartition("@")[-1]
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _create_gcode_source(
    config: MappingProxyType[str, Any],
    session: aiohttp.ClientSession,
    http_client: httpx.AsyncClient,
    printer: Printer,
    logger: Logger,
) -> GCodeFilamentSource | None:
    """
    Pick where this printer's per-slot filament data comes from.

    A GCode proxy URL, when set, is the only source: there is no fallback to
    the printer. Otherwise the G-code is read back from the printer, unless
    that option is off.
    """
    gcode_proxy_url = config.get(CONF_GCODE_PROXY_URL)
    if gcode_proxy_url:
        logger.info(
            "GCode proxy configured at %s for printer %s",
            _sanitize_url_for_log(gcode_proxy_url),
            printer.name,
        )
        return GCodeProxyClient(gcode_proxy_url, session)
    if not printer_download_enabled(printer, config):
        return None
    if printer.transport_type == TransportType.CC2_MQTT:
        # Straight to the printer, even with a forward proxy set: the proxy
        # relays HTTP with aiohttp, which rejects the CC2's /download reply.
        # Same token as uploads: the access code, or the default when unset.
        source: GCodeFilamentSource = CC2GCodeDownloader(
            printer.ip_address or "",
            config.get(CONF_CC2_ACCESS_CODE) or CC2_MQTT_DEFAULT_PASSWORD,
            http_client,
        )
    else:
        # The printer's own address, the one the SDCP client connects to.
        source = SdcpGCodeDownloader(printer.ip_address or "", http_client)
    logger.info(
        "Per-slot filament data for printer %s is read from its G-code on the printer",
        printer.name,
    )
    return source


class ElegooPrinterApiClient:
    """Sample API Client."""

    # Thumbnail fetch retry configuration
    _THUMBNAIL_MAX_RETRIES = 2
    _THUMBNAIL_RETRY_BASE_DELAY = 0.5  # seconds
    _THUMBNAIL_TIMEOUT = 10  # seconds

    _ip_address: str | None
    client: ElegooPrinterClient | ElegooMQTTClient | ElegooCC2Client
    _logger: Logger
    printer: Printer
    printer_data: PrinterData
    hass: HomeAssistant
    _mqtt_host: str
    _mqtt_port: int

    def __init__(
        self,
        printer: Printer,
        config: MappingProxyType[str, Any],
        logger: Logger,
        hass: HomeAssistant,
        config_entry: ConfigEntry | None = None,
    ) -> None:
        """
        Initialize the ElegooPrinterApiClient with a Printer object, configuration, and logger.

        Creates an internal ElegooPrinterClient for communication with the specified printer and sets up proxy server usage based on the configuration.
        """  # noqa: E501
        self._ip_address = printer.ip_address
        self._proxy_server_enabled: bool = config.get(CONF_PROXY_ENABLED, False)
        self._mqtt_broker_enabled: bool = config.get(CONF_MQTT_BROKER_ENABLED, False)
        self._allow_offline: bool = config.get(CONF_ALLOW_PRINTER_OFFLINE, False)
        # Set only when setup was *allowed* to complete with no connection at all
        # (#171). It is never set by a lost connection after a successful setup.
        self.offline_setup: bool = False
        self._logger = logger
        self.printer = printer
        self._hass_client = get_async_client(hass)
        self.server: ElegooPrinterServer | None = None
        self.mqtt_broker: ElegooMQTTBroker | None = None
        self.hass: HomeAssistant = hass
        self._config_entry = config_entry

    def _as_offline(self) -> ElegooPrinterApiClient:
        """
        Mark this client as intentionally offline and return it (#171).

        The entry stays *loaded* with a disconnected client, so this helper
        deliberately keeps every reference it has: it does not disconnect, does
        not release the embedded broker or the proxy server, does not zero the
        ``_proxy_server_enabled``/``_mqtt_broker_enabled`` flags and does not
        clear ``self.server``/``self.mqtt_broker``. Releasing them here would
        leak them -- ``async_unload_entry`` only releases what ``runtime_data.api``
        still holds -- and would deny the printer its own reconnect path back to
        a broker that is ours and still listening. Zeroing the proxy flag would
        leave a proxy user who came up offline unable to re-establish the proxy
        on reconnect. Each caller has already performed the teardown that is
        correct for its own path, and every exit that ran a connect attempt goes
        through :meth:`_close_half_open_transport` first.
        """
        self.offline_setup = True
        return self

    async def _close_half_open_transport(self) -> None:
        """
        Close the transport a failed connect attempt left half-open (#171).

        ``is_connected`` is the only signal the rest of the integration has that
        a client is offline: the coordinator's poll gate refuses to poll while it
        is false, and the poll's failure branch is what retries every 30 s. A
        client that comes up offline while its transport still reports
        ``is_connected`` would therefore pass that gate, answer from an empty
        cache and be published as a live reading — the exact stale-as-live bug
        #171 removes — and nothing would ever reconnect it.

        This is not hypothetical for MQTT: ``ElegooMQTTClient.connect_printer``
        sets ``_is_connected`` *before* the handshake and its own ``except``
        covers only the transport errors, so an unanswered handshake raises
        ``ElegooPrinterTimeoutError`` with the flag raised and the broker link
        still open. Disconnecting closes our link only; the embedded broker is a
        separate reference and is deliberately kept, so the printer that dials
        back in still finds it listening. On MQTT the polite goodbye costs one
        command timeout (10 s) because a powered-off printer cannot answer it —
        the same teardown the fail-loud path beside it has always done, and less
        than the cost of getting the flag wrong. It is worth knowing that this is
        now also the cost of every failed reconnect for an MQTT printer, which the
        30 s retry cadence makes a recurring 10 s; skipping the polite goodbye
        would need a transport-level "do not ask the printer" disconnect.
        """
        with contextlib.suppress(ElegooSDCPError, OSError, TimeoutError):
            await self.client.disconnect()

    async def _discover_printer_with_fallback(
        self,
        printer: Printer,
    ) -> bool:
        """
        Discover printer via direct IP first, with broadcast fallback.

        Returns:
            bool: True if printer is reachable, False otherwise.

        """
        # No IP configured - cannot verify reachability
        if not printer.ip_address:
            self._logger.debug(
                "No IP configured for printer %s, cannot verify reachability",
                printer.name,
            )
            return False

        discovery_addresses = {printer.ip_address}
        try:
            resolved_address = await self.hass.async_add_executor_job(
                socket.gethostbyname, printer.ip_address
            )
        except socket.gaierror as e:
            self._logger.debug(
                "Could not resolve configured printer address %s: %s",
                printer.ip_address,
                e,
            )
        else:
            discovery_addresses.add(resolved_address)

        # Try the configured address first (more efficient for cross-subnet)
        printer_reachable = False

        try:
            self._logger.debug(
                "Trying direct IP discovery for printer %s at %s",
                printer.name,
                printer.ip_address,
            )
            discovered_printers = await self.hass.async_add_executor_job(
                self.client.discover_printer, printer.ip_address
            )
            printer_reachable = any(
                p.ip_address in discovery_addresses for p in discovered_printers
            )
        except (OSError, RuntimeError, TimeoutError) as e:
            self._logger.debug(
                "Direct IP discovery failed for printer %s at %s: %s",
                printer.name,
                printer.ip_address,
                e,
            )

        # Fallback to broadcast if direct IP didn't work
        if not printer_reachable:
            try:
                self._logger.debug(
                    "Printer %s not found via direct IP, trying broadcast",
                    printer.name,
                )
                discovered_printers = await self.hass.async_add_executor_job(
                    self.client.discover_printer
                )
                printer_reachable = any(
                    p.ip_address in discovery_addresses for p in discovered_printers
                )
            except (OSError, RuntimeError, TimeoutError) as e:
                self._logger.warning(
                    "Broadcast discovery failed for printer %s at %s: %s",
                    printer.name,
                    printer.ip_address,
                    e,
                )

        # Neither UDP attempt answered. That is not the same as "the printer is
        # not there": a CC1 that cannot ping its default gateway declares its
        # network down and stops answering SDCP discovery while its control
        # socket on TCP 3030 stays open the whole time (#431). Ask the question
        # the integration actually depends on — does the port we dial answer? —
        # before declaring the printer unreachable. This is the reachability
        # gate for setup AND for reconnect(), which both call this method, so a
        # manual-IP entry for such a printer would otherwise sit in
        # "Failed setup, will retry" forever (#429).
        if not printer_reachable:
            port_is_open = await async_tcp_port_is_open(
                printer.ip_address,
                WEBSOCKET_PORT,
                wait_timeout=TCP_PROBE_TIMEOUT,
            )
            if port_is_open:
                self._logger.info(
                    "Printer %s at %s did not answer SDCP discovery but TCP %s is"
                    " open — proceeding on the live connection.",
                    printer.name,
                    printer.ip_address,
                    WEBSOCKET_PORT,
                )
                printer_reachable = True

        return printer_reachable

    @classmethod
    async def async_create(  # noqa: PLR0911, PLR0912, PLR0915, C901  # each tolerated offline exit (#171) adds a return
        cls,
        config: MappingProxyType[str, Any],
        logger: Logger,
        hass: HomeAssistant,
        config_entry: ConfigEntry | None = None,
    ) -> ElegooPrinterApiClient | None:
        """
        Asynchronously creates and initializes an ElegooPrinterApiClient instance.

        This method parses the configuration to construct a Printer object, optionally
        sets up a proxy server, and attempts to connect to the printer. It returns an
        initialized client instance on success, otherwise None.

        When the entry tolerates a powered-off printer (``allow_printer_offline``),
        an unreachable/refusing printer is not a failure: the disconnected client is
        returned with ``offline_setup`` set so setup can complete (#171). Any other
        failure — including a proxy or broker port already in use — still returns None.
        """
        printer = Printer.from_dict(dict(config), config=config)
        proxy_server_enabled: bool = config.get(CONF_PROXY_ENABLED, False)
        logger.debug(
            "CONFIGURATION %s", async_redact_data(config, {CONF_CC2_ACCESS_CODE})
        )
        self = ElegooPrinterApiClient(
            printer, config=config, logger=logger, hass=hass, config_entry=config_entry
        )
        session = async_get_clientsession(hass)

        # First, test if printer is reachable before starting proxy server
        logger.debug(
            "Testing connectivity to printer: %s at %s (transport: %s)",
            printer.name,
            printer.ip_address,
            printer.transport_type.value,
        )

        # Create appropriate client based on transport type
        if printer.transport_type == TransportType.JUPITER_HTTP:
            logger.info("Using Jupiter 2 HTTP transport for printer %s", printer.name)

            # Jupiter 2 printers run their own HTTP server - no embedded broker needed
            self.client = Jupiter2Client(
                printer_ip=printer.connection_host or printer.ip_address or "",
                logger=logger,
                printer=printer,
            )
            # No proxy or embedded broker for Jupiter 2
            self._proxy_server_enabled = False
            self._mqtt_broker_enabled = False

        elif printer.transport_type == TransportType.CC2_MQTT:
            logger.info("Using CC2 MQTT transport for printer %s", printer.name)

            # CC2 printers run their own MQTT broker - no embedded broker needed
            access_code = config.get(CONF_CC2_ACCESS_CODE)
            gcode_source = _create_gcode_source(
                config, session, self._hass_client, printer, logger
            )
            self.client = ElegooCC2Client(
                printer_ip=printer.connection_host or "",
                serial_number=printer.id or "",
                access_code=access_code,
                logger=logger,
                printer=printer,
                gcode_source=gcode_source,
            )
            # No proxy or embedded broker for CC2
            self._proxy_server_enabled = False
            self._mqtt_broker_enabled = False
            # Store the connection host (proxy when set) for the connectivity test
            self._mqtt_host = printer.connection_host or ""
            self._mqtt_port = 1883  # CC2 MQTT port

        elif printer.transport_type == TransportType.MQTT:
            logger.info("Using MQTT transport for printer %s", printer.name)

            external_ip = getattr(printer, "external_ip", None)
            mqtt_external_host = getattr(printer, "mqtt_external_host", None)

            if mqtt_external_host:
                # Use an external broker (e.g. Mosquitto) instead of starting
                # the embedded one.
                mqtt_host = mqtt_external_host
                mqtt_external_port = getattr(printer, "mqtt_external_port", None)
                mqtt_port = int(mqtt_external_port) if mqtt_external_port else MQTT_PORT
                # The printer should dial the external broker's own address by
                # default; external_ip remains an explicit override for setups
                # where mqtt_external_host (e.g. a Docker-internal name) isn't
                # what the printer can reach on the LAN.
                advertise_host = external_ip or mqtt_external_host
                logger.info(
                    "Using external MQTT broker %s:%s for printer %s",
                    mqtt_host,
                    mqtt_port,
                    printer.name,
                )
            else:
                # Start embedded MQTT broker (always enabled for MQTT printers)
                printer = await self._setup_mqtt_broker_if_enabled(printer)
                if printer is None:
                    # Broker failed to start
                    return None
                mqtt_host = "localhost"
                mqtt_port = (
                    self.mqtt_broker.port if self.mqtt_broker else MQTT_BROKER_PORT
                )
                # The printer always needs a LAN-reachable address for the M66666
                # redirect command -- "localhost" on its own firmware means its own
                # loopback, not Home Assistant.
                advertise_host = PrinterData.get_local_ip(
                    printer.ip_address, external_ip
                )

            self.client = ElegooMQTTClient(
                mqtt_host=mqtt_host,
                mqtt_port=mqtt_port,
                advertise_host=advertise_host,
                logger=logger,
                printer=printer,
            )
            # Ensure proxy state doesn't affect connection logic for MQTT
            self._proxy_server_enabled = False
            # Store broker settings for connectivity test
            self._mqtt_host = mqtt_host
            self._mqtt_port = mqtt_port
        else:
            logger.info("Using WebSocket/SDCP protocol for printer %s", printer.name)
            gcode_source = _create_gcode_source(
                config, session, self._hass_client, printer, logger
            )
            self.client = ElegooPrinterClient(
                printer.ip_address,
                config=config,
                logger=logger,
                session=session,
                gcode_source=gcode_source,
            )

        if config_entry is not None and isinstance(
            self.client, (ElegooCC2Client, ElegooPrinterClient, Jupiter2Client)
        ):
            # The print job and its data, as they were before a restart
            store = PrintJobStore.for_entry(hass, config_entry.entry_id)
            self.client.restore_gcode_job(await store.async_load())
            self.client.on_gcode_job_change = store.save

        # Test connectivity: for MQTT/CC2 test broker, for WebSocket test printer
        if isinstance(self.client, ElegooCC2Client):
            # For CC2, verify printer's MQTT broker is reachable
            try:
                _, writer = await asyncio.wait_for(
                    asyncio.open_connection(self._mqtt_host, self._mqtt_port),
                    timeout=5.0,
                )
                writer.close()
                await writer.wait_closed()
                printer_reachable = True
                logger.debug(
                    "CC2 printer MQTT broker at %s:%s is reachable",
                    self._mqtt_host,
                    self._mqtt_port,
                )
            except (asyncio.TimeoutError, ConnectionRefusedError, OSError) as e:
                # A powered-off CC2 fails exactly here: its broker is the
                # printer itself. With the offline option that is the expected
                # case, so it is recorded like the other tolerated exits (#171);
                # without the option it stays a warning, because then an
                # unreachable printer genuinely is a fault to look at.
                log_probe = logger.info if self._allow_offline else logger.warning
                log_probe(
                    "CC2 MQTT broker at %s:%s not reachable for printer %s: %s",
                    self._mqtt_host,
                    self._mqtt_port,
                    printer.name,
                    e,
                )
                printer_reachable = False
        elif isinstance(self.client, ElegooMQTTClient):
            # For MQTT, verify broker connectivity instead of printer
            try:
                _, writer = await asyncio.wait_for(
                    asyncio.open_connection(self._mqtt_host, self._mqtt_port),
                    timeout=5.0,
                )
                writer.close()
                await writer.wait_closed()
                printer_reachable = True
                logger.debug(
                    "MQTT broker at %s:%s is reachable",
                    self._mqtt_host,
                    self._mqtt_port,
                )
            except (asyncio.TimeoutError, ConnectionRefusedError, OSError) as e:
                # Same rule as the CC2 probe above: tolerated downtime is not a
                # fault (#171). This probe answers even when the printer is off
                # (the broker is ours), so it only fires for a broker problem.
                log_probe = logger.info if self._allow_offline else logger.warning
                log_probe(
                    "MQTT broker at %s:%s is not reachable for printer %s: %s",
                    self._mqtt_host,
                    self._mqtt_port,
                    printer.name,
                    e,
                )
                printer_reachable = False
        elif isinstance(self.client, Jupiter2Client):
            # For Jupiter 2, verify the printer's HTTP server is reachable
            try:
                _, writer = await asyncio.wait_for(
                    asyncio.open_connection(
                        printer.ip_address or "", JUPITER_HTTP_PORT
                    ),
                    timeout=5.0,
                )
                writer.close()
                await writer.wait_closed()
                printer_reachable = True
                logger.debug(
                    "Jupiter 2 HTTP server at %s:%s is reachable",
                    printer.ip_address,
                    JUPITER_HTTP_PORT,
                )
            except (asyncio.TimeoutError, ConnectionRefusedError, OSError) as e:
                log_probe = logger.info if self._allow_offline else logger.warning
                log_probe(
                    "Jupiter 2 HTTP server at %s:%s not reachable for printer %s: %s",
                    printer.ip_address,
                    JUPITER_HTTP_PORT,
                    printer.name,
                    e,
                )
                printer_reachable = False
        else:
            # For WebSocket, discover and test printer directly
            printer_reachable = await self._discover_printer_with_fallback(printer)

        if not printer_reachable:
            if self._allow_offline:
                logger.info(
                    "Printer %s at %s is not reachable — this entry tolerates a"
                    " powered-off printer, so setup continues in offline mode."
                    " Entities stay unavailable until the printer is reachable.",
                    printer.name,
                    printer.ip_address,
                )
                # Close whatever the failed probe left behind — through the
                # helper, like the two offline exits below: tearing down a client
                # that never connected can raise, and an exception escaping here
                # would put the entry in SETUP_ERROR rather than the tolerated
                # offline state this branch is producing.
                await self._close_half_open_transport()
                # The embedded broker reference is deliberately KEPT: the entry
                # stays loaded, so async_unload_entry is the release point and the
                # printer needs the broker to dial back in. Nothing has started the
                # proxy yet, so there is no proxy reference to consider here.
                return self._as_offline()
            logger.warning(
                "Printer %s at %s is not reachable. Stopping any started services.",
                printer.name,
                printer.ip_address,
            )
            # This is probably unnecessary, but let's disconnect for completeness
            await self.client.disconnect()
            # Release MQTT broker reference if it was acquired
            if self.mqtt_broker:
                await ElegooMQTTBroker.release_instance()
                self.mqtt_broker = None
            return None

        # Printer is reachable, now set up proxy if enabled
        # Note: MQTT/CC2 doesn't support proxy mode yet, only WebSocket does
        mqtt_clients = (ElegooMQTTClient, ElegooCC2Client, Jupiter2Client)
        if proxy_server_enabled and not isinstance(self.client, mqtt_clients):
            printer = await self._setup_proxy_if_enabled(printer)
            if printer is None:
                # Proxy was required but failed to start
                await self.client.disconnect()
                # Release proxy reference only if there's an active class-level ref
                if ElegooPrinterServer.has_reference():
                    await ElegooPrinterServer.release_reference()
                return None

        # Now connect to the printer (either direct or through proxy)
        target_ip = self.get_local_ip() if self.server else printer.ip_address
        logger.debug(
            "Connecting to printer: %s at %s with proxy enabled %s",
            printer.name,
            target_ip,
            proxy_server_enabled,
        )
        try:
            # MQTT/CC2 doesn't support proxy mode yet, only WebSocket does
            if isinstance(
                self.client, (ElegooMQTTClient, ElegooCC2Client, Jupiter2Client)
            ):
                connected = await self.client.connect_printer(printer)
            else:
                connected = await self.client.connect_printer(
                    printer, proxy_enabled=proxy_server_enabled
                )
            if not connected:
                if self._allow_offline:
                    logger.info(
                        "Printer %s did not answer the connect handshake — this entry"
                        " tolerates a powered-off printer, so setup continues in"
                        " offline mode. Entities stay unavailable until the printer"
                        " is reachable.",
                        printer.name,
                    )
                    # Close the link the failed attempt left behind (it is not
                    # guaranteed to have torn itself down) and keep the
                    # proxy/broker references plus both *_enabled flags so
                    # reconnect() can resume through them.
                    await self._close_half_open_transport()
                    return self._as_offline()
                # Release only our proxy reference if any
                if self.server:
                    await ElegooPrinterServer.release_reference()
                self.server = None
                # Release MQTT broker reference if it was acquired
                if self.mqtt_broker:
                    await ElegooMQTTBroker.release_instance()
                    self.mqtt_broker = None
                await self.client.disconnect()
                self._proxy_server_enabled = False
                self._mqtt_broker_enabled = False
                return None
            logger.info("Polling Started")

            # Update config entry with fresh printer data from successful connection
            await self._update_config_entry_if_needed(printer)

            return self  # noqa: TRY300
        except (ConnectionError, TimeoutError, ElegooPrinterConnectionError):
            if self._allow_offline:
                logger.info(
                    "Connecting to printer %s failed — this entry tolerates a"
                    " powered-off printer, so setup continues in offline mode."
                    " Entities stay unavailable until the printer is reachable.",
                    printer.name,
                )
                # The transports do NOT all tear down their own link before
                # raising (MQTT raises the handshake timeout with `_is_connected`
                # still true), and an offline client that still reports
                # `is_connected` slips past the coordinator's poll gate and
                # serves its cache as a live reading. Close the link, keep the
                # *_enabled flags and the proxy/broker references reconnect()
                # needs to resume through them.
                await self._close_half_open_transport()
                return self._as_offline()
            # Release only our proxy reference if any
            if self.server:
                await ElegooPrinterServer.release_reference()
            self.server = None
            # Release MQTT broker reference if it was acquired
            if self.mqtt_broker:
                await ElegooMQTTBroker.release_instance()
                self.mqtt_broker = None
            await self.client.disconnect()
            self._proxy_server_enabled = False
            self._mqtt_broker_enabled = False
            return None

    @property
    def is_connected(self) -> bool:
        """Return true if the client and server are connected to the printer."""
        if self._proxy_server_enabled:
            return (
                self.client.is_connected
                and self.server is not None
                and self.server.is_connected
            )
        return self.client.is_connected

    async def elegoo_disconnect(self) -> None:
        """Disconnect from the printer by closing the WebSocket connection."""
        await self.client.disconnect()

    async def elegoo_stop_mqtt_broker(self) -> None:
        """Release the MQTT broker reference if it is running."""
        if self.mqtt_broker:
            await ElegooMQTTBroker.release_instance()
            self.mqtt_broker = None

    def get_local_ip(self) -> str | None:
        """Get the local IP for the proxy server, falling back to the printer's IP."""
        if self.server:
            return self.server.get_local_ip()
        return self.printer.ip_address

    async def reconnect(self) -> bool:  # noqa: PLR0912
        """
        Asynchronously attempts to reconnect to the printer, using a proxy server if enabled.

        Never raises for a printer that is simply not there: a failed attempt is
        reported as ``False``, with the transport the attempt left behind closed.
        ``is_connected`` is the only signal the rest of the integration has that a
        client is offline, so a client that came back from a failed reconnect with
        its flag still raised would pass the coordinator's poll gate, answer from
        an empty cache and be published as a live reading — and nothing would ever
        reconnect it again (#171).

        Returns:
            bool: True if reconnection is successful, False otherwise.

        """  # noqa: E501
        printer = self.printer

        # First, test if printer/broker is reachable
        self._logger.debug(
            "Testing connectivity before reconnect to printer: %s at %s",
            printer.name,
            printer.ip_address,
        )

        # Test connectivity: MQTT/CC2 broker, Jupiter 2 HTTP, or WebSocket printer
        if isinstance(self.client, (ElegooMQTTClient, ElegooCC2Client)):
            # For MQTT/CC2, verify broker connectivity
            try:
                _, writer = await asyncio.wait_for(
                    asyncio.open_connection(self._mqtt_host, self._mqtt_port),
                    timeout=5.0,
                )
                writer.close()
                await writer.wait_closed()
                printer_reachable = True
            except (asyncio.TimeoutError, ConnectionRefusedError, OSError):
                printer_reachable = False
        elif isinstance(self.client, Jupiter2Client):
            # For Jupiter 2, verify the printer's HTTP server is reachable
            try:
                _, writer = await asyncio.wait_for(
                    asyncio.open_connection(
                        printer.ip_address or "", JUPITER_HTTP_PORT
                    ),
                    timeout=5.0,
                )
                writer.close()
                await writer.wait_closed()
                printer_reachable = True
            except (asyncio.TimeoutError, ConnectionRefusedError, OSError):
                printer_reachable = False
        else:
            # For WebSocket, discover and test printer
            printer_reachable = await self._discover_printer_with_fallback(printer)

        if not printer_reachable:
            self._logger.debug(
                "Printer %s at %s is not reachable during reconnect. Stopping proxies.",
                printer.name,
                printer.ip_address,
            )
            # Release only our proxy reference if any
            if self.server:
                await ElegooPrinterServer.release_reference()
            self.server = None
            return False

        # Printer is reachable, handle proxy server if enabled
        # Note: MQTT/CC2/Jupiter 2 doesn't support proxy mode, only WebSocket does
        mqtt_clients = (ElegooMQTTClient, ElegooCC2Client, Jupiter2Client)
        if self._proxy_server_enabled and not isinstance(self.client, mqtt_clients):
            # Release existing reference before creating new one
            if self.server is not None:
                await ElegooPrinterServer.release_reference()
            self.server = None

            printer = await self._setup_proxy_if_enabled(printer)
            if printer is None:
                # Proxy was required but failed to start during reconnect
                return False

        self._logger.debug(
            "Reconnecting to printer: %s proxy_enabled %s",
            printer.ip_address,
            self._proxy_server_enabled and self.server is not None,
        )
        # MQTT/CC2/Jupiter 2 doesn't support proxy mode, only WebSocket does
        try:
            if isinstance(
                self.client, (ElegooMQTTClient, ElegooCC2Client, Jupiter2Client)
            ):
                connected = await self.client.connect_printer(printer)
            else:
                connected = await self.client.connect_printer(
                    printer,
                    proxy_enabled=self._proxy_server_enabled
                    and self.server is not None,
                )
        except (ConnectionError, TimeoutError, *PRINT_TRANSPORT_ERRORS):
            # ``connect_printer`` can raise with its own ``is_connected`` already
            # raised: MQTT sets the flag *before* the handshake, and the
            # ``ElegooPrinterTimeoutError`` an unanswered handshake raises is not
            # one of the errors its own ``except`` covers
            # (``mqtt/client.py:220-296``). Letting it escape here — as the
            # coordinator's poll used to let it escape to Home Assistant — both
            # prints a traceback for a printer that is merely switched off and
            # leaves the entry convinced it is connected. Same handling as the
            # tolerated offline exits of ``async_create``: close the link, report
            # the failure, keep the proxy/broker references for the next attempt.
            self._logger.debug(
                "Reconnect attempt to printer %s raised, leaving it offline",
                printer.name,
                exc_info=True,
            )
            await self._close_half_open_transport()
            return False

        # Update config entry with fresh printer data if reconnection was successful
        if connected:
            await self._update_config_entry_if_needed(printer)
            return True

        # A transport that answers a plain "no" is expected to have torn its own
        # link down, and MQTT and the WebSocket client do — but the CC2 password
        # loop breaks out of its attempts *without* disconnecting when a
        # user-provided access code fails authentication
        # (``cc2/client.py:340-356``), so close defensively: an offline client
        # left reporting ``is_connected`` passes the poll gate and serves its
        # cache as a live reading, which is the bug #171 removes.
        await self._close_half_open_transport()
        return False

    async def async_get_status(self) -> PrinterData:
        """
        Asynchronously retrieves and updates the current status information from the connected printer.

        Returns:
            PrinterData: The latest status data of the printer.

        """  # noqa: E501
        self.printer_data = await self.client.get_printer_status()
        status = (
            self.printer_data.status.current_status
            if self.printer_data.status
            else None
        )
        self._logger.debug(
            "async_get_status() got printer_data (id: %s, status: %s)",
            id(self.printer_data),
            status,
        )
        return self.printer_data

    async def async_get_attributes(self) -> PrinterData:
        """
        Asynchronously retrieves and updates the printer's attribute data.

        Returns:
            PrinterData: The latest attribute information for the printer.

        """
        self.printer_data = await self.client.get_printer_attributes()
        return self.printer_data

    async def async_is_thumbnail_available(self) -> bool:
        """
        Check if the current print job's thumbnail image exists and returns a bool.

        Returns:
            bool: True if thumbnail image is available, or False otherwise.

        """
        thumbnail = await self.client.async_get_current_print_thumbnail()
        return thumbnail is not None

    async def async_get_thumbnail_url(
        self, *, include_history: bool = False
    ) -> str | None:
        """
        Asynchronously retrieves the current print job's thumbnail image as a string.

        Returns:
            str | None: The thumbnail image if available, or None if there is no active print job or thumbnail.

        """  # noqa: E501
        if task := await self.async_get_task(include_last_task=include_history):
            return task.thumbnail
        return None

    async def _fetch_thumbnail_with_retry(self, thumbnail_url: str) -> Any:
        """Fetch thumbnail with exponential backoff retry logic."""
        for attempt in range(self._THUMBNAIL_MAX_RETRIES + 1):
            try:
                response = await self._hass_client.get(
                    thumbnail_url,
                    timeout=self._THUMBNAIL_TIMEOUT,
                    follow_redirects=True,
                )
                response.raise_for_status()
            except (RequestError, HTTPStatusError) as e:
                if attempt < self._THUMBNAIL_MAX_RETRIES:
                    LOGGER.debug(
                        "Thumbnail fetch attempt %d failed, retrying: %s",
                        attempt + 1,
                        e,
                    )
                    await asyncio.sleep(self._THUMBNAIL_RETRY_BASE_DELAY * (2**attempt))
                    continue
                raise
            else:
                return response

        # This should never be reached due to raise above, but satisfy linter
        msg = "Failed to fetch thumbnail after all retries"
        raise RequestError(msg)

    async def async_get_thumbnail_image(
        self, task: PrintHistoryDetail | None = None
    ) -> ElegooImage | None:
        """
        Asynchronously retrieves the current print job's thumbnail image as Image.

        Returns:
            Image | None: The thumbnail image if available, or None if there is no active print job or thumbnail.

        """  # noqa: E501
        if task is None:
            LOGGER.debug("get_thumbnail no task, getting task")
            task = await self.async_get_task(include_last_task=False)

        if not task:
            LOGGER.debug("No task found")
            return None

        LOGGER.debug(
            "get_thumbnail got begin_time: %s url: %s",
            task.begin_time,
            task.thumbnail,
        )
        if task.thumbnail and task.begin_time is not None:
            LOGGER.debug("get_thumbnail getting thumbnail from url")

            # Handle data URI thumbnails (base64-encoded, from CC2 printers)
            if task.thumbnail.startswith("data:"):
                try:
                    # Parse data URI: data:<mediatype>;base64,<data>
                    header, b64_data = task.thumbnail.split(",", 1)
                    content_type = header.split(":")[1].split(";")[0]
                    image_bytes = base64.b64decode(b64_data)
                    return ElegooImage(
                        image_url=task.thumbnail,
                        image_bytes=image_bytes,
                        last_updated_timestamp=task.begin_time.timestamp(),
                        content_type=content_type or "image/png",
                    )
                except (ValueError, IndexError):
                    LOGGER.exception("Error decoding data URI thumbnail")
            else:
                return await self._fetch_thumbnail_from_url(task)

        LOGGER.debug("No task found")
        return None

    async def _fetch_thumbnail_from_url(
        self, task: PrintHistoryDetail
    ) -> ElegooImage | None:
        """Fetch thumbnail image from an HTTP URL."""
        thumbnail_url = task.thumbnail
        if self.printer.proxy_enabled:
            # Replace printer host with centralized proxy and set id=query
            try:
                external_ip = getattr(self.printer, "external_ip", None)
                proxy_ip = PrinterData.get_local_ip(
                    self.printer.ip_address, external_ip
                )
                parts = urlsplit(thumbnail_url)
                scheme = parts.scheme or "http"
                netloc = parts.netloc or self.printer.ip_address

                # Only rewrite if the URL points to our printer
                if self.printer.ip_address in netloc:
                    # Force proxy host:port
                    new_netloc = f"{proxy_ip}:{WEBSOCKET_PORT}"
                    # Merge/replace query id
                    q = dict(parse_qsl(parts.query, keep_blank_values=True))
                    q["id"] = self.printer.id
                    thumbnail_url = urlunsplit(
                        (
                            scheme,
                            new_netloc,
                            parts.path,
                            urlencode(q, doseq=True),
                            parts.fragment,
                        )
                    )
                    LOGGER.debug(
                        "Rewritten thumbnail URL from %s to %s",
                        task.thumbnail,
                        thumbnail_url,
                    )
            except (OSError, ValueError) as e:
                LOGGER.debug("Failed to rewrite thumbnail URL: %s", e)
                thumbnail_url = task.thumbnail

        try:
            response = await self._fetch_thumbnail_with_retry(thumbnail_url)
            LOGGER.debug("get_thumbnail response status: %s", response.status_code)
            raw_ct = response.headers.get("content-type", "")
            content_type = raw_ct.split(";", 1)[0].strip().lower() or "image/png"
            LOGGER.debug("get_thumbnail content-type: %s", content_type)

            if content_type == "image/png":
                # Normalize common header forms like "image/png; charset=binary"
                content_type = content_type.split(";", 1)[0].strip().lower()
                LOGGER.debug("get_thumbnail (FDM) content-type: %s", content_type)
                return ElegooImage(
                    image_url=task.thumbnail,
                    image_bytes=response.content,
                    last_updated_timestamp=task.begin_time.timestamp(),
                    content_type=content_type or "image/png",
                )

            with (
                PILImage.open(BytesIO(response.content)) as img,
                BytesIO() as output,
            ):
                rgb_img = img.convert("RGB")
                rgb_img.save(output, format="PNG")
                png_bytes = output.getvalue()
                LOGGER.debug("get_thumbnail converted image to png")
                return ElegooImage(
                    image_url=task.thumbnail,
                    image_bytes=png_bytes,
                    last_updated_timestamp=task.begin_time.timestamp(),
                    content_type="image/png",
                )
        except (
            ConnectionError,
            TimeoutError,
            UnidentifiedImageError,
            HTTPStatusError,
            RequestError,
        ) as e:
            LOGGER.error("Error fetching thumbnail: %s", e)
            return None

    async def async_get_thumbnail_bytes(self) -> bytes | None:
        """
        Asynchronously retrieves the current print job's thumbnail image as bytes.

        Returns:
            bytes | None: The thumbnail image if available, or None if there is no active print job or thumbnail.

        """  # noqa: E501
        if thumbnail_image := await self.async_get_thumbnail_image():
            return thumbnail_image.get_bytes()

        return None

    async def async_get_task(
        self, *, include_last_task: bool
    ) -> PrintHistoryDetail | None:
        """
        Asynchronously retrieves the current or last print task from the printer.

        Arguments:
            include_last_task (bool): Whether to include the last print task if no current task is active.

        Returns:
            PrintHistoryDetail | None: The current or last print task, or None if no task is available.

        """  # noqa: E501
        if current_task := await self.client.async_get_printer_current_task():
            return current_task
        if include_last_task and (
            last_task := await self.client.async_get_printer_last_task()
        ):
            return last_task

        return None

    async def async_get_current_task(self) -> PrintHistoryDetail | None:
        """
        Asynchronously retrieves details of the current print task from the printer.

        Returns:
            A list of PrintHistoryDetail objects representing the current print task, or None if no task is active.

        """  # noqa: E501
        current_task = await self.client.async_get_printer_current_task()
        if current_task:
            self.printer_data.current_job = current_task
            if current_task.task_id:
                self.printer_data.print_history[current_task.task_id] = current_task
            self._logger.debug(
                "async_get_current_task: Got task %s (begin: %s, end: %s)",
                current_task.task_id,
                current_task.begin_time,
                current_task.end_time,
            )
        else:
            self._logger.debug("async_get_current_task: No current task")
        return current_task

    async def async_get_print_history(
        self,
    ) -> dict[str, PrintHistoryDetail | None] | None:
        """
        Asynchronously retrieves the print history from the printer.

        Returns:
            A list of PrintHistoryDetail objects representing the print history, or None if no history is available.

        """  # noqa: E501
        return await self.client.async_get_printer_historical_tasks()

    async def set_fan_speed(self, percentage: int, fan: ElegooFan) -> None:
        """Set the speed of a fan."""
        await self.client.set_fan_speed(percentage, fan)

    async def async_set_print_speed(self, percentage: int) -> None:
        """Set the print speed."""
        await self.client.set_print_speed(percentage)

    async def async_set_target_nozzle_temp(self, temperature: int) -> None:
        """Set the target nozzle temperature."""
        await self.client.set_target_nozzle_temp(temperature)

    async def async_set_target_bed_temp(self, temperature: int) -> None:
        """Set the target bed temperature."""
        await self.client.set_target_bed_temp(temperature)

    async def async_get_printer_data(self) -> PrinterData:
        """
        Asynchronously retrieves and updates the printer's attribute data.

        Returns:
            PrinterData: The latest attribute information for the printer.

        """
        await self.async_get_attributes()
        await self.async_get_status()
        await self.async_get_print_history()
        await self.async_get_current_task()
        self.printer_data.calculate_current_job_end_time()
        status = (
            self.printer_data.status.current_status
            if self.printer_data.status
            else None
        )
        self._logger.debug(
            "async_get_printer_data() returning printer_data (id: %s, status: %s)",
            id(self.printer_data),
            status,
        )
        return self.printer_data

    async def async_get_canvas_status(self) -> dict[str, Any] | None:
        """Get Canvas/AMS status."""
        if self.client and hasattr(self.client, "get_canvas_status"):
            return await self.client.get_canvas_status()
        return None

    async def async_get_file_list(self) -> dict[str, PrinterFile]:
        """Fetch the files in the printer's local storage (CC2 only)."""
        if self.client and hasattr(self.client, "get_file_list"):
            return await self.client.get_file_list()
        return {}

    async def _setup_proxy_if_enabled(self, printer: Printer) -> Printer | None:
        """
        Set up proxy server if enabled and printer is reachable.

        Returns:
            Updated printer object with proxy IP, or None if proxy failed to start

        """
        if not self._proxy_server_enabled:
            return printer

        self._logger.debug("Printer is reachable. Starting proxy server.")
        try:
            self.server = await ElegooPrinterServer.async_create(
                logger=self._logger, hass=self.hass, printer=printer
            )
        except (OSError, ConfigEntryNotReady):
            # When proxy is explicitly enabled, server startup failures are fatal
            self._logger.exception(
                "Failed to start required proxy server; proxy ports may be in use."
            )
            # Clean up any partial state (only our reference)
            if self.server:
                await ElegooPrinterServer.release_reference()
            self.server = None
            return None
        else:
            self._logger.debug(
                "Calling get_printer with specific_printer: %s (MainboardID: %s)",
                printer.name,
                printer.id,
            )
            proxy_printer = self.server.get_printer(specific_printer=printer)
            proxy_printer.proxy_enabled = True
            self._logger.debug(
                "Got proxy printer: %s (MainboardID: %s)",
                proxy_printer.name,
                proxy_printer.id,
            )
            self.printer = proxy_printer
            return proxy_printer

    async def _setup_mqtt_broker_if_enabled(self, printer: Printer) -> Printer | None:
        """
        Set up embedded MQTT broker if enabled and printer uses MQTT protocol.

        Returns:
            Printer object on success, or None if broker failed to start

        """
        if not self._mqtt_broker_enabled:
            return printer

        self._logger.debug(
            "Getting shared MQTT broker instance for printer %s", printer.name
        )
        try:
            self.mqtt_broker = await ElegooMQTTBroker.get_instance()
        except OSError:
            # When broker is explicitly enabled, server startup failures are fatal
            self._logger.exception(
                "Failed to start required MQTT broker; port may be in use"
            )
            self.mqtt_broker = None
            return None
        else:
            self._logger.info(
                "Embedded MQTT broker ready on %s:%s",
                self.mqtt_broker.host,
                self.mqtt_broker.port,
            )
            return printer

    def _normalize_firmware_version(self, version: str) -> str:
        """
        Normalize firmware version to the expected format.

        The API expects format x.x.x where each x can be up to 5 digits.
        """
        if not version:
            return "1.1.0"

        # Remove any non-numeric characters except dots
        cleaned = re.sub(r"[^0-9.]", "", version)

        # Split by dots and ensure we have at least 3 parts
        parts = cleaned.split(".")

        # Pad or truncate to exactly 3 parts
        version_parts_count = 3
        while len(parts) < version_parts_count:
            parts.append("0")
        parts = parts[:version_parts_count]

        # Ensure each part is a valid number and not too long (max 5 digits)
        normalized_parts = []
        for part in parts:
            if not part or not part.isdigit():
                normalized_parts.append("0")
            else:
                # Limit to 5 digits as per API requirement
                normalized_parts.append(str(int(part))[:5])

        return ".".join(normalized_parts)

    async def async_check_firmware_update(self) -> dict[str, Any] | None:
        """
        Check for firmware updates from Elegoo servers.

        Returns:
            dict | None: Update information if available, None if check fails.

        """
        if not self.printer.model or not self.printer.firmware:
            LOGGER.warning(
                "Missing printer model or firmware version, cannot check for updates"
            )
            return None

        try:
            # Normalize the firmware version format
            firmware_version = self._normalize_firmware_version(self.printer.firmware)
            LOGGER.debug("Original firmware version: %s", self.printer.firmware)
            LOGGER.debug("Normalized firmware version: %s", firmware_version)

            # Construct the request parameters based on the API documentation
            params = {
                "machineType": f"ELEGOO {self.printer.model}",
                "machineId": 0,
                "version": firmware_version,
                "lan": "en",
                "firmwareType": 1,
            }

            url = f"{FIRMWARE_SERVICE_BASE_URL}{FIRMWARE_UPDATE_ENDPOINT}"
            LOGGER.debug("Checking for firmware updates")
            LOGGER.debug("URL: %s", url)
            LOGGER.debug("Params: %s", params)

            response = await self._hass_client.get(
                url,
                params=params,
                timeout=30,
                follow_redirects=True,
            )

            LOGGER.debug("Response status: %s", response.status_code)
            LOGGER.debug("Response headers: %s", dict(response.headers))

            response.raise_for_status()

            data = response.json()
            LOGGER.debug("Firmware update response: %s", data)

            # Validate response format
            if not isinstance(data, dict):
                warning_msg = (
                    "Firmware update API returned format error"
                    if isinstance(data, str) and "格式" in data
                    else "Firmware update response is not a dictionary"
                )
                LOGGER.warning("%s: %s", warning_msg, data)
                return None

            # Check if the dictionary response contains an error message
            if "error" in data:
                LOGGER.warning(
                    "Firmware update API returned error: %s", data.get("error")
                )
                return None

            # Extract the nested 'data' object from the response
            # The API wraps the actual update info in a 'data' field
            nested_data = data.get("data", data)
            return nested_data if isinstance(nested_data, dict) else data

        except (ConnectionError, TimeoutError, HTTPStatusError, RequestError) as err:
            LOGGER.error("Network error checking for firmware updates: %s", err)
        except (ValueError, KeyError) as err:
            LOGGER.error("Error parsing firmware update response: %s", err)

        return None

    async def async_is_firmware_update_available(self) -> bool:
        """
        Check if a firmware update is available.

        Returns:
            bool: True if update is available, False otherwise. False is also
                returned when the check could not be performed; use
                ``async_get_firmware_update_info`` to tell those apart.

        """
        info = await self.async_get_firmware_update_info()
        return bool(info.get("update_available")) if info else False

    async def async_get_firmware_update_info(self) -> dict[str, Any]:
        """
        Get detailed firmware update information.

        Returns:
            dict: Firmware update details including versions and changelog,
                or an empty dict when the check failed, so the coordinator
                keeps the last known result instead of reporting "no update".

        """
        update_data = await self.async_check_firmware_update()
        if not update_data:
            return {}

        return {
            "update_available": update_data.get("update", False),
            "current_version": self.printer.firmware,
            "latest_version": update_data.get("version"),
            "package_url": update_data.get("packageUrl"),
            "changelog": update_data.get("log"),
        }

    async def _update_config_entry_if_needed(self, printer: Printer) -> None:
        """
        Update the config entry with fresh printer data if anything has changed.

        This ensures the stored config stays in sync with the actual printer state.
        """
        try:
            # Use stored config entry reference if available
            config_entry = self._config_entry
            if not config_entry:
                LOGGER.debug(
                    "No config entry reference available for printer %s", printer.id
                )
                return

            # Convert current and new printer data for comparison
            current_data = dict(config_entry.data)
            new_data = printer.to_dict()

            # Compare key fields that might have changed
            fields_to_check = [
                "name",
                "model",
                "brand",
                "firmware",
                "protocol_type",
                "ip_address",
            ]
            has_changes = False

            for field in fields_to_check:
                current_value = current_data.get(field)
                new_value = new_data.get(field)
                if current_value != new_value and new_value is not None:
                    LOGGER.debug(
                        "Printer %s field '%s' changed: '%s' -> '%s'",
                        printer.name,
                        field,
                        current_value,
                        new_value,
                    )
                    has_changes = True

            if has_changes:
                LOGGER.info(
                    "Updating config entry for printer %s with fresh data",
                    printer.name,
                )
                # Update the config entry with the new printer data
                self.hass.config_entries.async_update_entry(
                    config_entry,
                    data=new_data,
                )
            else:
                LOGGER.debug(
                    "No config changes needed for printer %s",
                    printer.name,
                )

        except AttributeError as e:
            # Handle missing attributes in printer or config
            LOGGER.debug(
                "Missing attributes when updating config for printer %s: %s",
                printer.name,
                e,
            )
        except RuntimeError as e:
            # Handle Home Assistant state errors
            LOGGER.warning(
                "Home Assistant error updating config for printer %s: %s",
                printer.name,
                e,
            )
        except Exception as e:  # noqa: BLE001
            # Log unexpected errors but don't crash
            LOGGER.error(
                "Unexpected error updating config for printer %s: %s",
                printer.name,
                e,
                exc_info=True,
            )
