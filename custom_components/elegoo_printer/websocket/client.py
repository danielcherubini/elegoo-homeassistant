"""Elegoo Websocket Client for SDCP."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import socket
import time
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

import aiohttp
from aiohttp import ClientWebSocketResponse
from aiohttp.client import ClientWSTimeout

from custom_components.elegoo_printer.const import (
    DEFAULT_BROADCAST_ADDRESS,
    DEFAULT_FALLBACK_IP,
    WEBSOCKET_PORT,
)
from custom_components.elegoo_printer.gcode import PrintJob
from custom_components.elegoo_printer.gcode.download import (
    DOWNLOAD_MAX_ATTEMPTS,
    DOWNLOAD_RETRY_SECONDS,
    PrinterGCodeDownloader,
)
from custom_components.elegoo_printer.sdcp.const import (
    CMD_CONTINUE_PRINT,
    CMD_CONTROL_DEVICE,
    CMD_GET_CANVAS_STATUS,
    CMD_PAUSE_PRINT,
    CMD_REQUEST_ATTRIBUTES,
    CMD_REQUEST_STATUS_REFRESH,
    CMD_RETRIEVE_HISTORICAL_TASKS,
    CMD_RETRIEVE_TASK_DETAILS,
    CMD_SET_VIDEO_STREAM,
    CMD_STOP_PRINT,
    CMD_XYZ_HOME_CONTROL,
    DEBUG,
    LOGGER,
)
from custom_components.elegoo_printer.sdcp.exceptions import (
    PRINT_TRANSPORT_ERRORS,
    ElegooPrinterConfigurationError,
    ElegooPrinterConnectionError,
    ElegooPrinterNotConnectedError,
)
from custom_components.elegoo_printer.sdcp.models.ams import AMSStatus
from custom_components.elegoo_printer.sdcp.models.enums import ElegooMachineStatus
from custom_components.elegoo_printer.sdcp.models.printer import (
    FileFilamentData,
    Printer,
)
from custom_components.elegoo_printer.sdcp.models.status import PrinterStatus
from custom_components.elegoo_printer.sdcp.transport.base import (
    SdcpPrinterClient,
)
from custom_components.elegoo_printer.sdcp.transport.discovery import (
    perform_printer_discovery,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Mapping

    from custom_components.elegoo_printer.gcode import GCodeFilamentSource
    from custom_components.elegoo_printer.sdcp.models.enums import ElegooFan
    from custom_components.elegoo_printer.sdcp.models.print_history_detail import (
        PrintHistoryDetail,
    )
    from custom_components.elegoo_printer.sdcp.models.printer import PrinterData
    from custom_components.elegoo_printer.sdcp.models.status import LightStatus
    from custom_components.elegoo_printer.sdcp.types import (
        SDCPFrame,
        SDCPStatusMessage,
    )

logging.getLogger("websocket").setLevel(logging.CRITICAL)

# How a print in the history (cmd 321) ended, by its TaskStatus: measured 1
# for a completed print and 3 for a stopped one; 2 is an error in the SDCP
# spec.
_TASK_STATUS_RESULTS = {1: "complete", 2: "error", 3: "stopped"}

# Seconds to wait before asking the gcode source again for a print job that
# returned no data: the proxy may not have the file (e.g. it was printed from
# local storage and never passed through the proxy), or the printer download
# failed. A printer download also stops after DOWNLOAD_MAX_ATTEMPTS per job.
GCODE_PROXY_RETRY_SECONDS = 60


class ElegooPrinterClient(SdcpPrinterClient):
    """
    Client for interacting with an Elegoo printer.

    Uses the SDCP Protocol (https://github.com/cbd-tech/SDCP-Smart-Device-Control-Protocol-V3.0.0).
    Includes a local websocket proxy to allow multiple local clients to communicate with one printer.
    """  # noqa: E501

    def __init__(
        self,
        ip_address: str | None,
        session: aiohttp.ClientSession,
        logger: Any = LOGGER,
        config: MappingProxyType[str, Any] = MappingProxyType({}),
        gcode_source: GCodeFilamentSource | None = None,
    ) -> None:
        """
        Initialize an ElegooPrinterClient for communicating with an Elegoo 3D printer.

        Arguments:
            ip_address: The IP address of the target printer.
            session: The aiohttp client session.
            logger: The logger to use.
            config: A dictionary containing the config for the printer.
            gcode_source: Optional source of per-slot filament data: the gcode
                proxy client or the printer's G-code downloader.

        """
        if ip_address is None:
            msg = "IP address is required but not provided"
            raise ElegooPrinterConfigurationError(msg)
        self.ip_address: str = ip_address
        self.printer_websocket: ClientWebSocketResponse | None = None
        self.config = config
        super().__init__(
            logger, Printer.from_dict(dict(config)), gcode_source=gcode_source
        )
        self._session: aiohttp.ClientSession = session
        # The print job the per-slot filament data belongs to, and whether its
        # data has been fetched (or the file holds none)
        self._gcode_job: PrintJob | None = None
        self._gcode_job_done: bool = False
        self._gcode_filament_attempt_at: float = 0.0
        self._gcode_filament_attempts: int = 0
        self._gcode_filament_task: asyncio.Task | None = None
        # The source's reply the job's data was built from, kept to be saved
        self._gcode_payload: dict[str, Any] | None = None
        # Told of every change to the job and its data, to save them across
        # restarts; set by the API client
        self.on_gcode_job_change: Callable[[dict[str, Any]], None] | None = None

    def _transport_open(self) -> bool:
        """Report whether the ws transport is open (part of is_connected)."""
        return self.printer_websocket is not None and not self.printer_websocket.closed

    async def _publish_frame(self, frame: str) -> None:
        """Publish a request frame on the websocket."""
        # Race-window guard: is_connected already passed; the ws may have closed since.
        if self.printer_websocket is None:
            msg = "Not connected"
            raise ElegooPrinterNotConnectedError(msg)
        try:
            await self.printer_websocket.send_str(frame)
        except (OSError, aiohttp.ClientError) as e:
            self._is_connected = False
            self.logger.info("WebSocket connection closed error")
            raise ElegooPrinterConnectionError from e

    async def _on_disconnect(self) -> None:
        """Stop a filament fetch in progress and close the websocket connection."""
        # A reload starts a new client that fetches the same file again.
        fetch_task, self._gcode_filament_task = self._gcode_filament_task, None
        if fetch_task is not None and not fetch_task.done():
            fetch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await fetch_task
        if self.printer_websocket and not self.printer_websocket.closed:
            await self.printer_websocket.close()

    async def get_printer_status(self) -> PrinterData:
        """
        Retrieve the current status of the printer.

        Returns:
            The latest printer status information.

        """
        await self._send_printer_cmd(CMD_REQUEST_STATUS_REFRESH)
        return self.printer_data

    async def get_printer_attributes(self) -> PrinterData:
        """Retreves the printer attributes."""
        await self._send_printer_cmd(CMD_REQUEST_ATTRIBUTES)
        return self.printer_data

    async def async_get_printer_historical_tasks(
        self,
    ) -> dict[str, PrintHistoryDetail | None] | None:
        """Asynchronously gets the list of historical print tasks from the printer."""
        await self._send_printer_cmd(CMD_RETRIEVE_HISTORICAL_TASKS)
        return self.printer_data.print_history

    async def get_printer_task_detail(
        self, id_list: list[str]
    ) -> PrintHistoryDetail | None:
        """Retrieve historical tasks from the printer."""
        for task_id in id_list:
            if task := self.printer_data.print_history.get(task_id):
                return task
            await self._send_printer_cmd(
                CMD_RETRIEVE_TASK_DETAILS, data={"Id": [task_id]}
            )
            return self.printer_data.print_history.get(task_id)

        return None

    async def async_get_printer_current_task(self) -> PrintHistoryDetail | None:
        """
        Asynchronously retrieves the current print task details from the printer.

        Returns:
            The details of the current print task if available, otherwise None.

        """
        if task_id := self.printer_data.status.print_info.task_id:
            LOGGER.debug(f"get_printer_current_task task_id: {task_id}")
            task = await self.get_printer_task_detail([task_id])
            if task:
                LOGGER.debug(
                    f"get_printer_current_task: task from the api: {task.task_id}"
                )

            else:
                LOGGER.debug("get_printer_current_task: NO TASK FROM THE API")
            return task

        return None

    async def async_get_current_print_thumbnail(self) -> str | None:
        """
        Asynchronously retrieves the thumbnail URL of the current print task.

        Returns:
            The thumbnail URL if the current print task has one; otherwise, None.

        """
        if task := await self.async_get_printer_current_task():
            return task.thumbnail
        if last_task := await self.async_get_printer_last_task():
            return last_task.thumbnail

        return None

    async def set_light_status(self, light_status: LightStatus) -> None:
        """
        Set the printer's light status to the specified configuration.

        Arguments:
            light_status: The light status configuration to apply.

        """
        await self._send_printer_cmd(CMD_CONTROL_DEVICE, light_status.to_dict())

    async def print_pause(self) -> None:
        """Pause the current print."""
        await self._send_printer_cmd(CMD_PAUSE_PRINT, {})

    async def print_stop(self) -> None:
        """Stop the current print."""
        await self._send_printer_cmd(CMD_STOP_PRINT, {})

    async def print_resume(self) -> None:
        """Resume/continue the current print."""
        await self._send_printer_cmd(CMD_CONTINUE_PRINT, {})

    async def home_axis(self, axis: str) -> None:
        """
        Home one or more printer axes.

        Args:
            axis: Axis to home - "X", "Y", "Z", or "XYZ" for all axes

        """
        allowed_axes = {"X", "Y", "Z", "XYZ"}
        if axis not in allowed_axes:
            msg = (
                f"Invalid axis '{axis}'. "
                f"Must be one of: {', '.join(sorted(allowed_axes))}"
            )
            raise ValueError(msg)
        data = {"Axis": axis}
        await self._send_printer_cmd(CMD_XYZ_HOME_CONTROL, data)

    async def set_fan_speed(self, percentage: int, fan: ElegooFan) -> None:
        """
        Set the speed of a fan.

        percentage: 0 to 100
        """
        pct = max(0, min(100, int(percentage)))
        data = {"TargetFanSpeed": {fan.value: pct}}
        await self._send_printer_cmd(CMD_CONTROL_DEVICE, data)

    async def set_print_speed(self, percentage: int) -> None:
        """
        Set the print speed.

        percentage: 0 to 160
        """
        pct = max(0, min(160, int(percentage)))
        data = {"PrintSpeedPct": pct}
        await self._send_printer_cmd(CMD_CONTROL_DEVICE, data)

    async def set_target_nozzle_temp(self, temperature: int) -> None:
        """Set the target nozzle temperature."""
        clamped_temperature = max(0, min(320, int(temperature)))
        data = {"TempTargetNozzle": clamped_temperature}
        await self._send_printer_cmd(CMD_CONTROL_DEVICE, data)

    async def set_target_bed_temp(self, temperature: int) -> None:
        """Set the target bed temperature."""
        clamped_temperature = max(0, min(110, int(temperature)))
        data = {"TempTargetHotbed": clamped_temperature}
        await self._send_printer_cmd(CMD_CONTROL_DEVICE, data)

    async def get_canvas_status(self) -> None:
        """
        Request Canvas/AMS status (filament colors, active tray).

        SDCP replies asynchronously: the response arrives as a push frame
        handled by _canvas_handler, which stores the parsed result in
        printer_data.ams_status. Nothing useful is available to return here.
        """
        await self._send_printer_cmd(CMD_GET_CANVAS_STATUS, {})

    def discover_printer(
        self, broadcast_address: str = DEFAULT_BROADCAST_ADDRESS
    ) -> list[Printer]:
        """
        Broadcasts a UDP discovery message to locate Elegoo printers or proxies.

        Sends a discovery request and collects responses within a timeout period,
        returning a list of discovered printers. If no printers are found or a
        socket error occurs, returns an empty list.

        Arguments:
            broadcast_address: The network address to send the discovery message to.

        Returns:
            A list of discovered printers, or an empty list if none are found.

        """
        self.logger.info("Broadcasting for printer/proxy discovery...")
        discovered_printers = perform_printer_discovery(
            broadcast_address, logger=self.logger
        )

        for printer in discovered_printers:
            msg = f"Discovered: {printer.name} ({printer.ip_address})"
            self.logger.info(msg)

        if not discovered_printers:
            self.logger.debug("No printers found during discovery.")
        else:
            msg = f"Discovered {len(discovered_printers)} printer(s)."
            self.logger.debug(msg)

        # Filter out printers on the same IP as the server with "None" or "Proxy"
        local_ip = self.get_local_ip()
        return [
            p
            for p in discovered_printers
            if not (
                p.ip_address == local_ip and ("None" in p.name or "Proxy" in p.name)
            )
        ]

    def get_local_ip(self) -> str:
        """
        Determine the local IP address used for outbound communication to the printer.

        Returns:
            The local IP address, or "127.0.0.1" if detection fails.

        """
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                # Doesn't have to be reachable
                s.connect((self.ip_address or DEFAULT_FALLBACK_IP, 1))
                return s.getsockname()[0]
        except (socket.gaierror, OSError):
            return "127.0.0.1"

    async def connect_printer(self, printer: Printer, *, proxy_enabled: bool) -> bool:
        """Establish an asynchronous connection to the Elegoo printer."""
        if self.is_connected:
            self.logger.debug("Already connected")
            return True

        await self.disconnect()

        self.printer = printer
        self.printer.proxy_enabled = proxy_enabled
        msg = f"Connecting to printer: {self.printer.name} at {self.printer.ip_address} proxy_enabled: {proxy_enabled}"  # noqa: E501
        self.logger.info(msg)

        url = f"ws://{self.printer.ip_address}:{WEBSOCKET_PORT}/websocket"
        try:
            timeout = ClientWSTimeout()
            self.printer_websocket = await self._session.ws_connect(
                url, timeout=timeout, heartbeat=30
            )
            self._is_connected = True
            self._listener_task = self._start_listener()
            msg = f"Client successfully connected to: {self.printer.name}, via proxy: {proxy_enabled}"  # noqa: E501
            self.logger.info(msg)
            return True  # noqa: TRY300
        except (TimeoutError, aiohttp.ClientError) as e:
            msg = f"Failed to connect WebSocket to {self.printer.name}: {e}"
            self.logger.debug(msg)
            self.logger.info(
                "Will retry connecting to printer '%s' …",
                self.printer.name,
                exc_info=DEBUG,
            )
            await self.disconnect()
            return False

    def _ws_listener(self) -> Coroutine[Any, Any, None]:
        """Pinned-name listener alias (tests pin the ``_ws_listener`` name)."""
        return self._listen()

    async def _listen(self) -> None:
        """Listen for messages on the WebSocket and handle them."""
        if not self.printer_websocket:
            return

        try:
            async for msg in self.printer_websocket:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        self._parse_response(msg.data)
                    except Exception:
                        # A malformed frame must never kill the listener.
                        self.logger.exception("Failed to parse WebSocket message")
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    error_str = f"WebSocket connection error: {self.printer_websocket.exception()}"  # noqa: E501
                    self.logger.debug(error_str)
                    raise ElegooPrinterConnectionError(error_str)  # noqa: TRY301
        except asyncio.CancelledError:
            self.logger.debug("WebSocket listener cancelled.")
        except Exception as e:
            # Classify heartbeat/PONG timeouts explicitly
            error_msg = str(e)
            is_timeout = isinstance(e, asyncio.TimeoutError)
            is_heartbeat = "PONG" in error_msg or "heartbeat" in error_msg.lower()
            if is_timeout or is_heartbeat:
                self.logger.debug("WebSocket heartbeat timeout: %s", e)
            else:
                self.logger.exception("WebSocket listener exception: %s", e)  # noqa: TRY401
            raise ElegooPrinterConnectionError from e
        finally:
            self._is_connected = False
            self.logger.info("WebSocket listener stopped.")

    def _parse_response(self, response: str) -> None:
        """
        Parse and route an incoming JSON response message from the printer.

        Attempts to decode the response as JSON and dispatches it to the appropriate
        handler based on the message topic. Logs unknown topics, missing topics, and
        JSON decoding errors.

        Arguments:
            response: The JSON response message to parse.

        """
        try:
            data = json.loads(response)
            topic = data.get("Topic")
            if topic:
                parts = topic.split("/")
                if len(parts) < 2:  # noqa: PLR2004
                    self.logger.warning(
                        "Ignoring message with malformed Topic: %s", topic
                    )
                    return
                match parts[1]:
                    case "response":
                        self._response_handler(data)
                    case "status":
                        self._status_handler(data)
                    case "attributes":
                        self._attributes_handler(data)
                    case "notice":
                        msg = f"notice >> \n{json.dumps(data, indent=5)}"
                        self.logger.debug(msg)
                    case "error":
                        msg = f"error >> \n{json.dumps(data, indent=5)}"
                        self.logger.debug(msg)
                    case _:
                        self.logger.debug("--- UNKNOWN MESSAGE ---")
                        self.logger.debug(data)
                        self.logger.debug("--- UNKNOWN MESSAGE ---")
            else:
                self.logger.warning("Received message without 'Topic'")
                msg = f"Message content: {response}"
                self.logger.debug(msg)
        except json.JSONDecodeError:
            self.logger.exception("Invalid JSON received")

    def _response_handler(self, data: SDCPFrame) -> None:
        """
        Handle response messages by dispatching to the appropriate handler based on the command type.

        Routes print history and video stream response data to their respective
        handlers according to the command ID in the response.

        Arguments:
            data: The response data.

        """  # noqa: E501
        if DEBUG:
            msg = f"response >> \n{json.dumps(data, indent=5)}"
            self.logger.debug(msg)
        try:
            inner_data = data.get("Data")
            if inner_data:
                request_id = inner_data.get("RequestID")
                if request_id:
                    task = asyncio.create_task(self._set_response_event(request_id))
                    self._background_tasks.add(task)
                    task.add_done_callback(self._background_tasks.discard)
                data_data = inner_data.get("Data", {})
                cmd: int = inner_data.get("Cmd", 0)
                if cmd == CMD_RETRIEVE_HISTORICAL_TASKS:
                    self._handle_push_frame("print_history", data_data)
                elif cmd == CMD_RETRIEVE_TASK_DETAILS:
                    self._handle_push_frame("print_history_detail", data_data)
                elif cmd == CMD_SET_VIDEO_STREAM:
                    self._handle_push_frame("elegoo_video", data_data)
                elif cmd == CMD_GET_CANVAS_STATUS:
                    self._canvas_handler(data_data)
        except json.JSONDecodeError:
            self.logger.exception("Invalid JSON")

    def _status_handler(self, data: SDCPStatusMessage) -> None:
        """
        Parse and updates the printer's status information from the provided data.

        ws shape: the whole frame is fed to the model (the ws printer sends
        status fields within the frame) and the gcode-filament hook runs.

        Arguments:
            data: Dictionary containing the printer status information in JSON-compatible format.

        """  # noqa: E501
        if DEBUG:
            msg = f"status >> \n{json.dumps(data, indent=5)}"
            self.logger.info(msg)
        printer_status = PrinterStatus.from_json(
            json.dumps(data), self.printer.printer_type
        )
        self._invalidate_task_detail_on_status_change(
            self.printer_data.status, printer_status
        )
        self.printer_data.status = printer_status
        self._maybe_fetch_gcode_filament(
            printer_status.print_info.filename,
            printer_status.print_info.task_id,
        )
        self._report_gcode_job()

    def _invalidate_task_detail_on_status_change(
        self, previous: PrinterStatus, current: PrinterStatus
    ) -> None:
        """
        Drop the cached detail of the running task when its print status changes.

        Task detail (Cmd 321) is the only place an SDCP FDM printer reports
        *why* a job paused or failed (``ErrorStatusReason``, e.g. filament
        runout), but ``get_printer_task_detail`` serves the cached copy once
        a task has been fetched, so the reason captured at job start was
        never refreshed. Elegoo's own web UI re-requests task detail when
        the print status changes to paused; doing the same on every status
        change for the same task keeps the reason current (it also clears
        again after a resume). Resetting the entry to ``None`` keeps the key
        in ``print_history`` and makes the next poll fetch fresh detail.
        """
        task_id = current.print_info.task_id
        if (
            task_id
            and task_id == previous.print_info.task_id
            and current.print_info.status != previous.print_info.status
            and self.printer_data.print_history.get(task_id) is not None
        ):
            self.logger.debug(
                "Print status of task %s changed %s -> %s; refreshing task detail",
                task_id,
                previous.print_info.status,
                current.print_info.status,
            )
            self.printer_data.print_history[task_id] = None

    def _maybe_fetch_gcode_filament(
        self, filename: str | None, task_id: str | None
    ) -> None:
        """
        Fetch per-slot filament data for the print job, at the right moment.

        Keyed on the job (task_id, filename): task_id is unique per job, so
        re-printing the same filename refetches fresh data. The proxy is asked
        while the job runs, at most every GCODE_PROXY_RETRY_SECONDS until it
        has data. The printer serves its files only while it is idle ("device
        busy" mid-print), so a printer download waits for the job to end
        (idle again after it was seen printing) and gets DOWNLOAD_MAX_ATTEMPTS
        tries, DOWNLOAD_RETRY_SECONDS apart. The printer stops reporting the
        job then, so the job seen while printing is the one read. Either way one
        fetch runs at a time, and the data keeps the job's task id and how it
        ended until the next print starts.
        """
        if not self._gcode_source:
            return
        machine_idle = (
            self.printer_data.status.current_status == ElegooMachineStatus.IDLE
        )
        # For a printer download, a job named while the machine is idle has
        # not started (or is a report left over from a reboot): the last
        # print's data stays until one runs. The proxy is asked regardless.
        downloading = isinstance(self._gcode_source, PrinterGCodeDownloader)
        if filename and task_id and not (downloading and machine_idle):
            self._note_gcode_job(task_id, filename)
        job = self._gcode_job
        if job is None:
            return
        print_info = self.printer_data.status.print_info
        job.note_status(
            print_info.status,
            print_info.current_layer,
            machine_idle=machine_idle,
        )
        data = self.printer_data.gcode_filament_data
        if data is not None:
            job.label(data)
        if not self._gcode_fetch_due(job_reported=bool(filename and task_id)):
            return
        self._gcode_filament_attempt_at = time.monotonic()
        self._gcode_filament_attempts += 1
        task = asyncio.create_task(self._fetch_gcode_filament(job))
        self._gcode_filament_task = task
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    def _gcode_fetch_due(self, *, job_reported: bool) -> bool:
        """
        Whether to start a fetch for the remembered job now.

        Arguments:
            job_reported: Whether the printer still reports the job, i.e. it
                has not ended yet.

        """
        if self._gcode_job_done:
            return False
        is_download = isinstance(self._gcode_source, PrinterGCodeDownloader)
        if is_download:
            if self._gcode_job is None or not self._gcode_job.ended:
                return False
            if self._gcode_filament_attempts >= DOWNLOAD_MAX_ATTEMPTS:
                return False
        elif not job_reported:
            return False
        if self._gcode_filament_task is not None:
            if not self._gcode_filament_task.done():
                return False
            self._gcode_filament_task = None
        retry_seconds = (
            DOWNLOAD_RETRY_SECONDS if is_download else GCODE_PROXY_RETRY_SECONDS
        )
        return not (
            self._gcode_filament_attempts
            and time.monotonic() - self._gcode_filament_attempt_at < retry_seconds
        )

    def _note_gcode_job(self, task_id: str, filename: str) -> None:
        """Remember the print job the printer reports; a new job replaces it."""
        job = self._gcode_job
        if job is not None and (job.task_id, job.filename) == (task_id, filename):
            return
        # The fetch belongs to the previous job; its result is not wanted.
        if self._gcode_filament_task is not None:
            self._gcode_filament_task.cancel()
            self._gcode_filament_task = None
        self._gcode_job = PrintJob(task_id, filename)
        self._gcode_job_done = False
        self._gcode_filament_attempts = 0
        self._gcode_payload = None
        self.printer_data.gcode_filament_data = None

    def gcode_job_state(self) -> dict[str, Any] | None:
        """
        Return the job and its per-slot data, as saved across restarts.

        Only for a printer download: the proxy is asked again on its own.
        """
        job = self._gcode_job
        if job is None or not isinstance(self._gcode_source, PrinterGCodeDownloader):
            return None
        return {"job": job.to_dict(), "payload": self._gcode_payload}

    def restore_gcode_job(self, state: Mapping[str, Any] | None) -> None:
        """
        Pick up the job saved before a restart, and its data if it was read.

        A job that was still printing is followed on from where it was; one
        that ended while Home Assistant was down is read once the printer is
        seen idle, with how it ended taken from the print history.
        """
        if not state or not isinstance(self._gcode_source, PrinterGCodeDownloader):
            return
        job = PrintJob.from_dict(state.get("job") or {})
        if job is None:
            return
        self._gcode_job = job
        self._gcode_job_done = False
        self._gcode_filament_attempts = 0
        payload = state.get("payload")
        data = FileFilamentData.from_proxy_payload(payload) if payload else None
        if data is not None:
            job.label(data)
            self._gcode_payload = payload
            self.printer_data.gcode_filament_data = data
            self._gcode_job_done = True

    def _report_gcode_job(self) -> None:
        """Hand the job and its data on to be saved."""
        if self.on_gcode_job_change is None:
            return
        if (state := self.gcode_job_state()) is not None:
            self.on_gcode_job_change(state)

    async def _history_result(self, task_id: str) -> tuple[str | None, int | None]:
        """
        How a print ended, and its last layer, from the printer's history.

        Always asked of the printer: the detail cached for the thumbnail was
        fetched while the print ran, before it had a result. The cache is
        left in place (the current job and the history service read it too);
        the reply replaces the entry, and an entry that is still the cached
        one means the printer did not answer for this print.
        """
        cached = self.printer_data.print_history.get(task_id)
        try:
            await self._send_printer_cmd(
                CMD_RETRIEVE_TASK_DETAILS, data={"Id": [task_id]}
            )
        except PRINT_TRANSPORT_ERRORS:
            return None, None
        task = self.printer_data.print_history.get(task_id)
        if task is None or task is cached:
            self.logger.warning(
                "Print %s is not in the printer's print history: how it ended "
                "is not known, so its filament use is left empty",
                task_id,
            )
            return None, None
        if task.task_status not in _TASK_STATUS_RESULTS:
            self.logger.warning(
                "Print history has task status %s for %s, which is not known: "
                "its filament use is left empty",
                task.task_status,
                task_id,
            )
        return _TASK_STATUS_RESULTS.get(task.task_status), task.already_print_layer

    async def _fetch_gcode_filament(self, job: PrintJob) -> None:
        """
        Fetch per-slot filament data for a print job from the gcode source.

        The filename goes to the source as SDCP status reports it (e.g.
        ``/local/file.gcode``): the printer download needs the storage path,
        and the proxy client reduces it to the bare upload name itself.
        """
        if not self._gcode_source:
            return
        if job.end_unseen:
            # It ended while Home Assistant was down or the printer was out
            # of reach: the history says how, and at which layer.
            job.apply_history(*await self._history_result(job.task_id))
        payload = await self._gcode_source.fetch_filament_data(
            job.filename, stopped_at_layer=job.stopped_at_layer
        )
        if job is not self._gcode_job:
            # A newer print job started while this one was being fetched.
            self.logger.debug(
                "Dropped filament data for superseded job %s", job.filename
            )
            return
        if payload == {}:
            # The file was read and has no per-slot usage lines: fetching it
            # again would find the same, so this job counts as done.
            self._gcode_job_done = True
            return
        if not payload:
            self.logger.debug("No per-slot filament data for %s yet", job.filename)
            return
        filament_data = FileFilamentData.from_proxy_payload(payload)
        if filament_data is None:
            self.logger.debug("Per-slot filament payload empty for %s", job.filename)
            return
        job.label(filament_data)
        self._gcode_payload = payload
        self.printer_data.gcode_filament_data = filament_data
        self._gcode_job_done = True
        self._report_gcode_job()
        self.logger.debug("Per-slot filament data cached for %s", job.filename)

    def _attributes_handler(self, data: dict[str, Any]) -> None:
        """
        Parse and updates the printer's attribute data (ws shape).

        ws feeds the whole frame; the actual parse / apply / sync step is
        shared on the base.

        Arguments:
            data: Dictionary containing printer attribute information.

        """
        if DEBUG:
            msg = f"attributes >> \n{json.dumps(data, indent=5)}"
            self.logger.info(msg)
        self._apply_attributes(data)

    def _canvas_handler(self, data: dict[str, Any]) -> None:
        """Parse Canvas/AMS status response and update printer_data."""
        try:
            ack = data.get("Ack", -1)
            if ack != 0:
                self.logger.debug("Canvas status request returned Ack=%s", ack)
                return

            ams_status = AMSStatus(data)
            self.printer_data.ams_status = ams_status
            self.logger.debug("Canvas status updated: %s", ams_status)
        except (KeyError, ValueError, TypeError):
            self.logger.exception("Failed to parse Canvas status")

    async def _set_response_event(self, request_id: str) -> asyncio.Event:
        """Set the event for a given request ID."""
        async with self._response_lock:
            if event := self._response_events.get(request_id):
                event.set()
            elif DEBUG:
                self.logger.debug("No waiter found for RequestID=%s", request_id)
