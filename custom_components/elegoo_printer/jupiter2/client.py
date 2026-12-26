"""
Jupiter 2 ("Elegoo5") HTTP client.

The Jupiter 2 speaks a plain HTTP/JSON API on port 8080 (the same protocol
Lychee Slicer's WifiElegoo5Printer driver and Elegoo SatelLite use), not
SDCP. Session model, from the slicer:

- GET /login with an X-Client-IP header returns {"api_key": ...}; every
  authenticated request sends that key in the x-api-key header.
- Status is polled with GET /info and GET /status; the api key is kept for
  the lifetime of the connection (logout only on teardown), because the
  same session is used for pause/resume/stop.

httpx is used (not aiohttp) for the same reason the G-code downloader is:
printer HTTP stacks answer with inconsistent framing that aiohttp rejects.
"""

from __future__ import annotations

import asyncio
import re
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

import httpx

from custom_components.elegoo_printer.sdcp.exceptions import (
    ElegooPrinterConnectionError,
    ElegooPrinterNotConnectedError,
)
from custom_components.elegoo_printer.sdcp.models.print_history_detail import (
    PrintHistoryDetail,
)
from custom_components.elegoo_printer.sdcp.models.printer import Printer, PrinterData

from .const import (
    JUPITER_FILE_SERVER_PATH,
    JUPITER_FILE_SERVER_PORT,
    JUPITER_HEADER_API_KEY,
    JUPITER_HEADER_CLIENT_IP,
    JUPITER_HTTP_PORT,
    JUPITER_MAX_CONSECUTIVE_FAILURES,
    JUPITER_ROUTE_DELETE,
    JUPITER_ROUTE_FILES,
    JUPITER_ROUTE_HISTORY,
    JUPITER_ROUTE_INFO,
    JUPITER_ROUTE_LIVE_CAMERA,
    JUPITER_ROUTE_LOGIN,
    JUPITER_ROUTE_LOGOUT,
    JUPITER_ROUTE_PRINT_PAUSE,
    JUPITER_ROUTE_PRINT_START,
    JUPITER_ROUTE_PRINT_STOP,
    JUPITER_ROUTE_SPACE,
    JUPITER_ROUTE_STATUS,
    JUPITER_STATUS_TIMEOUT,
    LOGGER,
)
from .models import JupiterStatusMapper
from .thumbnail import history_thumbnails

if TYPE_CHECKING:
    from custom_components.elegoo_printer.sdcp.models.video import ElegooVideo

# The body is JSON stringified inside a form-encoded request, exactly as the
# slicer sends it.
_CONTENT_TYPE = "application/x-www-form-urlencoded"
_USER_AGENT = "elegoo-homeassistant"
_HTTP_OK = 200
_HTTP_ERROR_THRESHOLD = 400
_LOGIN_SUCCESS_CODE = 200
_TASK_STATUS_ACTIVE = 4


class JupiterLoginRefusedError(ElegooPrinterConnectionError):
    """The printer answered login but refused authenticated access."""


class Jupiter2Client:
    """HTTP client for Jupiter 2 printers (Elegoo5 protocol)."""

    def __init__(
        self,
        printer_ip: str,
        *,
        logger: Any = LOGGER,
        printer: Printer | None = None,
        client_factory: Any | None = None,
    ) -> None:
        """
        Initialize a Jupiter2Client.

        Arguments:
            printer_ip: The IP address of the printer.
            logger: The logger to use.
            printer: Optional Printer object with existing configuration.
            client_factory: Optional httpx client factory (test seam).
                Called as ``client_factory(base_url=..., timeout=...)`` and
                must return an ``httpx.AsyncClient``.

        """
        self.printer_ip = printer_ip
        self.logger = logger
        self.printer: Printer = printer or Printer()
        self.printer_data = PrinterData(printer=self.printer)
        self._client_factory = client_factory

        self.api_key: str | None = None
        # The printer has a single upload session for all chunks.
        self.upload_lock = asyncio.Lock()
        self._login_lock = asyncio.Lock()
        self.client_ip: str | None = None
        self._http: httpx.AsyncClient | None = None
        self._is_connected = False
        self._consecutive_failures = 0
        # Identity captured from /info during the connect handshake, so
        # attributes can be served before the first poll.
        self._info: dict[str, Any] = {}
        self._status: dict[str, Any] = {}

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    @property
    def is_connected(self) -> bool:
        """Return whether HTTP polling is connected, independently of login."""
        return self._is_connected and self._http is not None

    async def ensure_authenticated(self) -> str:
        """Acquire a key for an authenticated operation, preserving status access."""
        async with self._login_lock:
            if self.api_key:
                return self.api_key
            if not self.is_connected:
                msg = "Printer not connected"
                raise ElegooPrinterNotConnectedError(msg)
            return await self._login()

    def _base_url(self) -> str:
        """Return the printer's HTTP base URL (proxy host when configured)."""
        host = self.printer.connection_host or self.printer_ip
        return f"http://{host}:{JUPITER_HTTP_PORT}"

    def _make_http(self) -> httpx.AsyncClient:
        """Build the underlying httpx client, honouring the test seam."""
        if self._client_factory is not None:
            return self._client_factory(
                base_url=self._base_url(),
                timeout=JUPITER_STATUS_TIMEOUT,
            )
        return httpx.AsyncClient(
            base_url=self._base_url(),
            timeout=JUPITER_STATUS_TIMEOUT,
            headers={"User-Agent": _USER_AGENT},
        )

    async def connect_printer(self, printer: Printer) -> bool:
        """
        Connect for HTTP polling and attempt to acquire authenticated access.

        Arguments:
            printer: The Printer object to connect to.

        Returns:
            True if login or unauthenticated status polling succeeded.

        """
        if self.is_connected:
            return True

        await self.disconnect()

        self.printer = printer
        self.printer_ip = printer.connection_host or self.printer_ip

        self._http = self._make_http()
        try:
            try:
                await self._login()
            except JupiterLoginRefusedError as err:
                # A refused binding still permits /info and /status. Verify
                # both before allowing setup and the coordinator to proceed.
                self._is_connected = True
                await self.refresh_status()
                self.logger.info("Jupiter 2 connected for status polling only: %s", err)
        except ElegooPrinterConnectionError:
            self.logger.exception(
                "Failed to connect to Jupiter 2 printer %s at %s:%s",
                printer.name,
                self.printer_ip,
                JUPITER_HTTP_PORT,
            )
            self._is_connected = False
            self.api_key = None
            self.client_ip = None
            await self._close_http()
            raise

        self._is_connected = True
        self._consecutive_failures = 0
        self.logger.info(
            "Connected to Jupiter 2 printer %s at %s:%s",
            printer.name,
            self.printer_ip,
            JUPITER_HTTP_PORT,
        )
        return True

    async def disconnect(self) -> None:
        """End the session (logout is best-effort) and close the client."""
        try:
            if self._http is not None and self.api_key and self._is_connected:
                with suppress(
                    ElegooPrinterConnectionError, ElegooPrinterNotConnectedError
                ):
                    await self._request(
                        "POST", JUPITER_ROUTE_LOGOUT, auth=True, log_errors=False
                    )
        finally:
            self.api_key = None
            self.client_ip = None
            self._info = {}
            self._status = {}
            self._is_connected = False
            self._consecutive_failures = 0
            await self._close_http()

    async def _close_http(self) -> None:
        """Close the underlying http client, tolerating teardown errors."""
        if self._http is None:
            return
        http, self._http = self._http, None
        try:
            await http.aclose()
        except (httpx.HTTPError, OSError) as err:
            self.logger.debug("Error closing Jupiter 2 http client: %r", err)

    async def _login(self) -> str:
        """GET /login with the X-Client-IP header; store the returned key."""
        # The printer expects to see our address on the segment it shares
        # with us; resolve it the same way the rest of the integration does.
        self.client_ip = (
            PrinterData.get_local_ip(
                self.printer_ip, getattr(self.printer, "external_ip", None)
            )
            or "127.0.0.1"
        )
        response = await self._raw_request(
            "GET",
            JUPITER_ROUTE_LOGIN,
            headers={JUPITER_HEADER_CLIENT_IP: self.client_ip},
        )
        body = self._parse_json(response)
        # Login uses {timestamp, code, msg, api_key} — not {success, message}.
        # code=200 means success; any other code means refusal (e.g. 400 =
        # "IP already bound by <other>"). Surface the msg for diagnostics.
        code = body.get("code")
        api_key = body.get("api_key")
        if code != _LOGIN_SUCCESS_CODE or not api_key:
            # Surface the printer's own msg (e.g. "IP already bound by <ip>")
            # for diagnostics; the single-client binding model means another
            # app (Lychee, SatelLite) may hold the session.
            msg = body.get("msg") or body.get("message") or "no message"
            error_msg = f"Printer refused the login (code={code}): {msg}"
            self.api_key = None
            self.client_ip = None
            if isinstance(code, int) and code != _LOGIN_SUCCESS_CODE:
                raise JupiterLoginRefusedError(error_msg)
            raise ElegooPrinterConnectionError(error_msg)
        self.api_key = api_key
        return api_key

    # ------------------------------------------------------------------
    # HTTP plumbing
    # ------------------------------------------------------------------

    async def _raw_request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Issue one HTTP request; raise ElegooPrinterConnectionError on I/O failure."""
        if self._http is None:
            msg = "Not connected to the Jupiter 2 printer"
            raise ElegooPrinterNotConnectedError(msg)
        try:
            kwargs: dict[str, Any] = {"headers": headers or {}}
            if data is not None:
                kwargs["data"] = data
            response = await self._http.request(method, path, **kwargs)
        except (httpx.TimeoutException, httpx.NetworkError, httpx.HTTPError) as err:
            msg = f"Request {method} {path} to Jupiter 2 printer failed: {err!r}"
            raise ElegooPrinterConnectionError(msg) from err
        return response

    @staticmethod
    def _parse_json(response: httpx.Response) -> dict[str, Any]:
        """Parse the printer's JSON reply; a non-dict body is a protocol error."""
        try:
            body = response.json()
        except ValueError as err:
            msg = f"Unparseable reply from the Jupiter 2 printer: {err}"
            raise ElegooPrinterConnectionError(msg) from err
        if not isinstance(body, dict):
            msg = "Unrecognised reply shape from the Jupiter 2 printer"
            raise ElegooPrinterConnectionError(msg)
        return body

    async def _request(
        self,
        method: str,
        path: str,
        *,
        auth: bool = True,
        form_data: dict[str, str] | None = None,
        log_errors: bool = True,
    ) -> dict[str, Any]:
        """
        Issue an authenticated request and return its parsed JSON body.

        Arguments:
            method: The HTTP method.
            path: The route (see const.JUPITER_ROUTE_*).
            auth: Whether to attach the x-api-key header.
            form_data: When set, the body is sent form-encoded with these
                fields (the slicer JSON-encodes the payload first).
            log_errors: Log the failure at warning level; disable for
                best-effort calls (logout).

        """
        headers: dict[str, str] = {}
        if auth:
            headers[JUPITER_HEADER_API_KEY] = await self.ensure_authenticated()
            if form_data is not None:
                headers["Content-Type"] = _CONTENT_TYPE

        data = None
        if form_data is not None:
            data = {key: str(value) for key, value in form_data.items()}

        response = await self._raw_request(method, path, headers=headers, data=data)
        if response.status_code >= _HTTP_ERROR_THRESHOLD:
            if log_errors:
                self.logger.warning(
                    "Jupiter 2 request %s %s failed: HTTP %s",
                    method,
                    path,
                    response.status_code,
                )
            msg = (
                f"Jupiter 2 request {method} {path} failed: HTTP {response.status_code}"
            )
            raise ElegooPrinterConnectionError(msg)
        return self._parse_json(response)

    def _note_success(self) -> None:
        """Reset the failure counter after a successful round trip."""
        self._consecutive_failures = 0
        self._is_connected = True

    def _note_failure(self, err: BaseException) -> None:  # noqa: ARG002
        """
        Count a failed round trip; drop the session after too many.

        Mirrors the slicer: MAX_FAILED_REQUEST consecutive failures mean the
        printer is gone, and the api key, client ip and camera url are reset.
        """
        self._consecutive_failures += 1
        if self._consecutive_failures >= JUPITER_MAX_CONSECUTIVE_FAILURES:
            self.logger.info(
                "Jupiter 2 printer lost after %d consecutive failed requests",
                self._consecutive_failures,
            )
            self._is_connected = False
            self.api_key = None
            self.client_ip = None
            self._info = {}
            self._status = {}
            self._consecutive_failures = 0

    # ------------------------------------------------------------------
    # Status polling
    # ------------------------------------------------------------------

    async def refresh_status(self) -> None:
        """
        Poll /info and /status and cache the mapped result.

        Raises:
            ElegooPrinterConnectionError: on transport failure.
            ElegooPrinterNotConnectedError: when the session is dropped.

        """
        if not self.is_connected:
            msg = "Printer not connected, cannot fetch data."
            raise ElegooPrinterNotConnectedError(msg)
        try:
            info_task = asyncio.ensure_future(
                self._request("GET", JUPITER_ROUTE_INFO, auth=False)
            )
            # /status does not require the api key (verified live): the
            # coordinator can poll status even when another app holds the
            # single-client binding and login fails.
            status_task = asyncio.ensure_future(
                self._request("GET", JUPITER_ROUTE_STATUS, auth=False)
            )
            info, status = await asyncio.gather(info_task, status_task)
        except (httpx.HTTPError, ElegooPrinterConnectionError) as err:
            self._note_failure(err)
            raise
        except BaseException:
            self._note_failure(ElegooPrinterConnectionError("unexpected"))
            raise

        if not info.get("success", False):
            self._note_failure(ElegooPrinterConnectionError("info not successful"))
            msg = "The printer's /info reply is not successful"
            raise ElegooPrinterConnectionError(msg)
        if not status.get("success", False):
            self._note_failure(ElegooPrinterConnectionError("status not successful"))
            msg = "The printer's /status reply is not successful"
            raise ElegooPrinterConnectionError(msg)

        self._info = info
        self._status = status
        self._note_success()

        # Fetch free space (auth required) — best effort, None on failure.
        free_space = None
        if self.api_key:
            try:
                space_body = await self._request("GET", JUPITER_ROUTE_SPACE, auth=True)
                space = space_body.get("space")
                free_space = int(space) if isinstance(space, (int, float)) else None
            except (ElegooPrinterConnectionError, ElegooPrinterNotConnectedError):
                pass

        self.printer_data.status = JupiterStatusMapper.map_status(
            info, status, self.printer.printer_type
        )
        self.printer_data.attributes = JupiterStatusMapper.map_attributes(
            info, self.printer, free_space=free_space
        )
        self.printer_data.printer = self.printer

    async def get_printer_status(self) -> PrinterData:
        """Return the current printer status."""
        if not self.is_connected:
            # Serve the cache the way the MQTT clients do, but never present
            # a dropped session as live data: the coordinator's _ensure_connected
            # gate reads is_connected first, so this path only runs when the
            # caller bypassed it (tests, direct use).
            if self.printer_data.status is None:
                msg = "Printer not connected, cannot fetch data."
                raise ElegooPrinterNotConnectedError(msg)
            return self.printer_data
        await self.refresh_status()
        return self.printer_data

    async def get_printer_attributes(self) -> PrinterData:
        """Return the printer attributes."""
        if not self.is_connected:
            if self.printer_data.attributes is None:
                msg = "Printer not connected, cannot fetch data."
                raise ElegooPrinterNotConnectedError(msg)
            return self.printer_data
        await self.refresh_status()
        return self.printer_data

    # ------------------------------------------------------------------
    # Tasks and video
    # ------------------------------------------------------------------

    async def async_get_printer_historical_tasks(
        self,
    ) -> dict[str, PrintHistoryDetail | None] | None:
        """
        Return the print history from /api/history.

        Fetches the history on each call (the endpoint is lightweight and
        returns the full list with 116x116 thumbnails). Populates the
        printer_data.print_history cache so that
        async_get_printer_current_task can find the active job by uuid.
        """
        if self.is_connected and self.api_key:
            await self._fetch_and_cache_history()
        return self.printer_data.print_history

    async def _fetch_and_cache_history(self) -> None:
        """Fetch /api/history and populate printer_data.print_history."""
        if not self.is_connected or not self.api_key:
            return
        try:
            raw = await self.get_print_history()
        except Exception:  # noqa: BLE001
            return
        if not raw:
            return
        thumbnails = await asyncio.to_thread(history_thumbnails, raw)
        history: dict[str, PrintHistoryDetail] = {}
        for entry, thumbnail in zip(raw, thumbnails, strict=True):
            task_id = str(entry.get("uuid", entry.get("id", "")))
            if not task_id:
                continue
            # state_id: 0=completed, 1=printing, 2=canceled, 3=error
            # Map to SDCP TaskStatus: 1=done, 4=active
            state_id = entry.get("state_id", 0)
            task_status = _TASK_STATUS_ACTIVE if state_id == 1 else 1
            begin_time = entry.get("start_time")
            duration = entry.get("time", 0)
            end_time = (
                begin_time + duration if begin_time is not None and duration else None
            )
            history[task_id] = PrintHistoryDetail(
                {
                    "TaskId": task_id,
                    "TaskName": entry.get("name"),
                    "TaskStatus": task_status,
                    "BeginTime": begin_time,
                    "EndTime": end_time,
                    "AlreadyPrintLayer": entry.get("layer", 0),
                    "Thumbnail": thumbnail,
                    "SliceInformation": {
                        "total_layer_numbers": entry.get("layer"),
                        "volume": entry.get("volume"),
                        "print_time": duration,
                    },
                }
            )
        if history:
            self.printer_data.print_history = history

    async def async_get_printer_current_task(self) -> PrintHistoryDetail | None:
        """Use matching history details before synthesizing a live-status task."""
        if self.printer_data.status is None:
            return None
        print_info = self.printer_data.status.print_info
        if not print_info.filename:
            return None
        task_id = print_info.task_id
        if not task_id:
            return None
        history = self.printer_data.print_history
        task = history.get(task_id)
        if task is not None and not task_id.startswith("jupiter2_"):
            return task

        # Live status uses a filename-derived ID, while history uses UUIDs.
        # Match state as well as name so a new run cannot inherit the details
        # of an older completed print of the same file.
        filename = PurePosixPath(print_info.filename).name
        active = self._print_active(print_info)
        matches = [
            candidate
            for candidate in history.values()
            if candidate is not None
            and candidate.task_id
            and not candidate.task_id.startswith("jupiter2_")
            and candidate.task_name
            and PurePosixPath(candidate.task_name).name == filename
            and (candidate.task_status == _TASK_STATUS_ACTIVE) == active
        ]
        if matches:
            return max(
                matches,
                key=lambda candidate: candidate.begin_time
                or datetime.min.replace(tzinfo=UTC),
            )

        if task is None:
            task = PrintHistoryDetail(
                {
                    "TaskId": task_id,
                    "TaskName": print_info.filename,
                    "TaskStatus": _TASK_STATUS_ACTIVE if active else 1,
                }
            )
            self.printer_data.print_history[task_id] = task
        else:
            task.task_status = _TASK_STATUS_ACTIVE if active else 1
        return task

    @staticmethod
    def _print_active(print_info: Any) -> bool:
        """Whether the job is still moving: not complete, stopped or idle."""
        status = getattr(print_info, "status", None)
        from custom_components.elegoo_printer.sdcp.models.enums import (  # noqa: PLC0415
            ElegooPrintStatus,
        )

        return status not in (
            ElegooPrintStatus.COMPLETE,
            ElegooPrintStatus.STOPPED,
            ElegooPrintStatus.IDLE,
        )

    async def async_get_printer_last_task(self) -> PrintHistoryDetail | None:
        """Retrieve last task."""
        if self.printer_data.print_history:
            return next(iter(self.printer_data.print_history.values()))
        return None

    async def async_get_current_print_thumbnail(self) -> str | None:
        """Return None (the Jupiter 2 has no thumbnail endpoint)."""
        return None

    async def set_printer_video_stream(self, *, enable: bool) -> None:
        """
        Enable or disable the printer's video stream.

        No-op for the Jupiter 2: the RTSP server (v4l2rtspserver on port 8554)
        is always running. The "enable" step that the SDCP printers need is
        the HTTP login session, which is handled by connect_printer() and is
        already active when this method is reached.
        """

    async def get_printer_video(self, *, enable: bool = False) -> ElegooVideo:  # noqa: ARG002
        """
        Retrieve the live camera's RTSP URL.

        The camera (when fitted) is addressed over RTSP; the URL is requested
        from /api/printer/livecamera and cached on the printer_data video.
        The enable kwarg is accepted for interface compatibility but is a
        no-op (see set_printer_video_stream).
        """
        video = self.printer_data.video
        if not video.video_url:
            # The RTSP server produces frames only while an HTTP session is
            # active (login + /api/printer/livecamera call). If we don't hold
            # the binding yet, attempt a login so the stream actually flows.
            if not self.api_key and self._http is not None:
                try:
                    await self.ensure_authenticated()
                except ElegooPrinterConnectionError:
                    self.logger.debug(
                        "Could not acquire session for camera; "
                        "stream may be idle without an active login"
                    )
            if self.api_key:
                # Preferred: ask the printer for the canonical URL.
                try:
                    body = await self._request(
                        "GET", JUPITER_ROUTE_LIVE_CAMERA, auth=True
                    )
                except (ElegooPrinterConnectionError, ElegooPrinterNotConnectedError):
                    self.logger.debug(
                        "Live camera URL request failed; falling back to local"
                    )
                    body = None
                if body and body.get("success") and body.get("rtsp_url"):
                    video.video_url = str(body["rtsp_url"])
            # Fallback: the RTSP server (v4l2rtspserver) always listens on
            # port 8554 at /camera. This works without the login session,
            # so the camera stays available in status-only mode (when
            # another app holds the single-client binding).
            if not video.video_url:
                host = self.printer.connection_host or self.printer_ip
                if host:
                    video.video_url = f"rtsp://{host}:8554/camera"
        return video

    # ------------------------------------------------------------------
    # Files and space
    # ------------------------------------------------------------------

    async def get_free_space(self) -> int | None:
        """Return the free space on the printer in bytes, or None."""
        if not self.is_connected:
            msg = "Printer not connected, cannot fetch data."
            raise ElegooPrinterNotConnectedError(msg)
        body = await self._request("GET", JUPITER_ROUTE_SPACE, auth=True)
        space = body.get("space")
        if isinstance(space, (int, float)):
            return int(space)
        return None

    async def get_print_history(self) -> list[dict[str, Any]]:
        """
        Fetch the print history from /api/history (auth required).

        Returns a list of raw history dicts (newest first). Each entry has:
        id, name, path, time (seconds), uuid, layer, state_id, start_time,
        volume (mm^3), state_str, image_w, image_h, image_b64.

        Returns [] on error (route may not exist on older firmware).
        """
        if not self.is_connected:
            return []
        try:
            body = await self._request("GET", JUPITER_ROUTE_HISTORY, auth=True)
        except (ElegooPrinterConnectionError, ElegooPrinterNotConnectedError):
            self.logger.debug("History endpoint not available")
            return []
        if not body.get("success"):
            self.logger.debug("History endpoint returned no success")
            return []
        historys = body.get("historys")
        if isinstance(historys, list):
            return [h for h in historys if isinstance(h, dict)]
        return []

    async def _fetch_file_list_port80(self) -> dict[str, Any]:
        """
        Parse the BusyBox httpd directory listing on port 80 /video/.

        The Jupiter 2 serves its .goo files over a plain HTTP file server
        (separate from the 8080 API). No auth required. Returns name->entry
        dict with size in bytes.
        """
        file_server_url = f"http://{self.printer_ip}:{JUPITER_FILE_SERVER_PORT}{JUPITER_FILE_SERVER_PATH}"
        try:
            response = await self._http.get(file_server_url)
            if response.status_code != _HTTP_OK:
                return {}
        except (httpx.TimeoutException, httpx.NetworkError, httpx.HTTPError):
            self.logger.debug("File server on port 80 not reachable")
            return {}
        html = response.text
        result: dict[str, Any] = {}
        # BusyBox httpd format:
        # <li><strong><a href='/video/name.goo'>name.goo</a></strong>
        #   <br /><small>modified: ...<br />type - SIZE kbyte<br /></small></li>
        for match in re.finditer(
            r"<a href='/video/([^']+)'>[^<]+</a>.*?-\s*([\d.]+)\s*kbyte",
            html,
            re.DOTALL,
        ):
            name = match.group(1)
            # Skip the parent-directory entry (href='/video/../') and any
            # path-traversal-looking names.
            if name in ("..", "") or name.startswith(("/", "../")):
                continue
            size_kb = float(match.group(2))
            result[name] = {
                "name": name,
                "size": int(size_kb * 1024),
                "path": f"/video/{name}",
            }
        return result

    async def get_file_list(self) -> dict[str, Any]:
        """
        List the files in the printer's local storage.

        Tries /api/files on port 8080 first (auth), then falls back to the
        BusyBox httpd directory listing on port 80 (no auth). Returns a
        name->entry dict; empty dict if neither source is available.
        """
        if not self.is_connected:
            msg = "Printer not connected, cannot fetch data."
            raise ElegooPrinterNotConnectedError(msg)
        # Primary: /api/files on 8080 (may not exist on all firmware)
        try:
            body = await self._request("GET", JUPITER_ROUTE_FILES, auth=True)
            if body.get("success", False):
                files = body.get("files")
                result: dict[str, Any] = {}
                if isinstance(files, list):
                    for entry in files:
                        if isinstance(entry, dict) and entry.get("name"):
                            result[str(entry["name"])] = entry
                if result:
                    return result
        except ElegooPrinterConnectionError:
            pass
        # Fallback: port 80 file server (no auth, no session needed)
        return await self._fetch_file_list_port80()

    async def delete_file(self, filename: str) -> bool:
        """
        Delete a file from the printer via /api/delete (auth required).

        Returns True on success, False on failure.
        """
        if not self.is_connected:
            return False
        try:
            body = await self._request(
                "POST",
                JUPITER_ROUTE_DELETE,
                auth=True,
                form_data={"path": f"/mnt/UDISK/{filename}"},
            )
        except (ElegooPrinterConnectionError, ElegooPrinterNotConnectedError):
            return False
        return bool(body.get("success"))

    # ------------------------------------------------------------------
    # G-code job (no-op: Jupiter 2 has no filament data source)
    # ------------------------------------------------------------------

    def restore_gcode_job(self, data: dict[str, Any] | None) -> None:
        """Restore a gcode job from a previous session (no-op for Jupiter 2)."""

    on_gcode_job_change: Any = None

    # ------------------------------------------------------------------
    # Print control
    # ------------------------------------------------------------------

    async def print_start(self, filename: str, *, overwrite: bool = False) -> None:
        """
        Start printing a file that is already in the printer's local storage.

        The file path is sent with a leading slash, exactly as the slicer
        sends it: {"file_path": "/<filename>", "overwrite": false, "type": "local"}.
        """
        if not self.is_connected:
            msg = "Printer not connected, cannot fetch data."
            raise ElegooPrinterNotConnectedError(msg)
        body = await self._request(
            "POST",
            JUPITER_ROUTE_PRINT_START,
            auth=True,
            form_data={
                "file_path": f"/{filename}",
                "overwrite": "true" if overwrite else "false",
                "type": "local",
            },
        )
        if not body.get("success", False):
            msg = f"Printer refused the job: {body.get('message', 'no message')}"
            raise ElegooPrinterConnectionError(msg)
        self.logger.info("Print started: %s", filename)

    async def print_pause(self) -> None:
        """Pause the current print."""
        await self._set_pause(pause=True)

    async def print_resume(self) -> None:
        """Resume the current print."""
        await self._set_pause(pause=False)

    async def _set_pause(self, *, pause: bool) -> None:
        """POST /api/print/pause with the pause flag (the same route both ways)."""
        if not self.is_connected:
            msg = "Printer not connected, cannot fetch data."
            raise ElegooPrinterNotConnectedError(msg)
        body = await self._request(
            "POST",
            JUPITER_ROUTE_PRINT_PAUSE,
            auth=True,
            form_data={"pause": "true" if pause else "false"},
        )
        if not body.get("success", False):
            msg = (
                f"Printer refused the pause command: "
                f"{body.get('message', 'no message')}"
            )
            raise ElegooPrinterConnectionError(msg)

    async def print_stop(self) -> None:
        """Stop the current print."""
        if not self.is_connected:
            msg = "Printer not connected, cannot fetch data."
            raise ElegooPrinterNotConnectedError(msg)
        body = await self._request("POST", JUPITER_ROUTE_PRINT_STOP, auth=True)
        if not body.get("success", False):
            msg = (
                f"Printer refused the stop command: {body.get('message', 'no message')}"
            )
            raise ElegooPrinterConnectionError(msg)
