"""
Read a print's G-code back from the printer that is printing it.

Both printers serve back the file that was uploaded, byte for byte (measured
2026-11-06 against the copies elegoo-printer-proxy captured at upload time; see
docs/CC2_PROTOCOL.md, "Downloading a file"). The parser needs only the two ends
of the file, so only those are kept, whatever the file's size. For a print
that stopped early, the whole file is also replayed as it streams through
(gcode/replay.py), to estimate how much of each filament the print used.

- Centauri Carbon 2: ``GET /download?X-Token=<token>&file_name=<name>`` on port
  80. The printer ignores Range, so the whole file is streamed through. A name
  it does not have gets no answer at all; the read timeout ends the wait.
- SDCP printers (Centauri Carbon): ``GET /local/<name>`` on the WebSocket port
  3030, without authentication. Explicit byte ranges work, so two small
  requests read the ends. A suffix range (``bytes=-N``) does not: it returns
  the whole file. A replay streams the whole file instead.

Both use Home Assistant's shared httpx client rather than aiohttp. The CC2
answers with both ``Content-Length`` and ``Transfer-Encoding: chunked``, which
aiohttp 3.11, 3.12 and 3.13 reject as a malformed response. httpx follows the
chunked framing, and the body it returned matched the upload-time copy byte for
byte (measured 2026-11-07).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import quote

import httpx

from custom_components.elegoo_printer.const import WEBSOCKET_PORT
from custom_components.elegoo_printer.gcode import USAGE_UNTIL_STOP, USAGE_WHOLE_PRINT
from custom_components.elegoo_printer.gcode.parser import (
    HEAD_SIZE,
    TAIL_SIZE,
    build_filament_payload,
    parse_gcode,
)
from custom_components.elegoo_printer.gcode.replay import ExtrusionReplay

if TYPE_CHECKING:
    from collections.abc import Mapping

_LOGGER = logging.getLogger(__name__)

CC2_HTTP_PORT = 80
# 5 s to connect and 15 s for each read. The read timeout also ends the CC2's
# silence for a name it does not have.
DOWNLOAD_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
# The whole download: about 2 GB at the 7.5 MB/s measured from a CC2 over Wi-Fi.
DOWNLOAD_TOTAL_SECONDS = 300
# Tries per print job, at least DOWNLOAD_RETRY_SECONDS apart. A file that could
# not be read three times will not be read for this print (it may be on a USB
# drive, or from a slicer that writes no usage lines). A CC2 download moves the
# whole file, so it is capped per job rather than repeated on every status push.
DOWNLOAD_MAX_ATTEMPTS = 3
DOWNLOAD_RETRY_SECONDS = 60
_CHUNK_SIZE = 65_536
# Replaying a stopped print's extrusion is CPU work on the event loop, about
# 54 MB/s: a large file of it would hold the loop for seconds, so it gives
# the loop a turn after every this many bytes (well under 0.1 s of work).
_REPLAY_YIELD_BYTES = 2 * 1024 * 1024
_CONTENT_RANGE = re.compile(r"bytes\s+\d+-\d+/(\d+)")


class GCodeEnds(NamedTuple):
    """The first and last bytes of a G-code file, and the file's size."""

    head: bytes
    tail: bytes
    file_size: int


class _EndsBuffer:
    """Keep the first HEAD_SIZE and the last TAIL_SIZE bytes of a stream."""

    def __init__(self, replay: ExtrusionReplay | None = None) -> None:
        """Start empty, replaying every chunk when ``replay`` is given."""
        self.head = bytearray()
        self.tail = bytearray()
        self.size = 0
        self._replay = replay

    def feed(self, chunk: bytes) -> None:
        """Add the next chunk of the stream."""
        if self._replay is not None:
            self._replay.feed(chunk)
        if len(self.head) < HEAD_SIZE:
            self.head += chunk[: HEAD_SIZE - len(self.head)]
        self.tail += chunk
        excess = len(self.tail) - TAIL_SIZE
        if excess > 0:
            del self.tail[:excess]
        self.size += len(chunk)


async def _read_ends_of_body(
    response: httpx.Response, replay: ExtrusionReplay | None = None
) -> GCodeEnds:
    """Stream a response body through, keeping only its two ends."""
    buffer = _EndsBuffer(replay)
    since_yield = 0
    async for chunk in response.aiter_bytes(_CHUNK_SIZE):
        buffer.feed(chunk)
        if replay is not None:
            since_yield += len(chunk)
            if since_yield >= _REPLAY_YIELD_BYTES:
                since_yield = 0
                await asyncio.sleep(0)
    if replay is not None:
        replay.finish()
    return GCodeEnds(bytes(buffer.head), bytes(buffer.tail), buffer.size)


def _apply_stop(
    filament: dict[str, Any], replay: ExtrusionReplay, stopped_at_layer: int
) -> None:
    """
    Turn the slicer's whole-print figures into what was used by the stop.

    Each slot's grams, length, volume and cost are scaled by the share of that
    slot's replayed extrusion done by the stop. The slicer's grams stay as
    ``planned_per_slot_grams``. A file without layer markers is left as it is.
    """
    grams = filament.get("per_slot_grams") or []
    slots = max(len(grams), len(filament.get("per_slot_mm") or []))
    if stopped_at_layer >= replay.layer_count and replay.layer_count:
        filament["usage"] = USAGE_WHOLE_PRINT
        return
    fractions = replay.used_fractions(stopped_at_layer, slots)
    if fractions is None:
        return
    for key in ("per_slot_grams", "per_slot_mm", "per_slot_cm3", "per_slot_cost"):
        values = filament.get(key) or []
        filament[key] = [
            round(value * fraction, 2)
            for value, fraction in zip(values, fractions, strict=False)
        ]
    filament["planned_per_slot_grams"] = grams
    filament["total_grams"] = round(sum(filament["per_slot_grams"]), 2)
    if filament.get("per_slot_cost"):
        filament["total_cost"] = round(sum(filament["per_slot_cost"]), 2)
    elif filament.get("total_cost") is not None and sum(grams) > 0:
        # Only a total cost in the file: scale it by the share of grams used.
        share = filament["total_grams"] / sum(grams)
        filament["total_cost"] = round(filament["total_cost"] * share, 2)
    filament["usage"] = USAGE_UNTIL_STOP
    filament["stopped_at_layer"] = stopped_at_layer


def _file_size(headers: Mapping[str, str]) -> int | None:
    """Return the total size from ``Content-Range: bytes 0-4095/123456``."""
    match = _CONTENT_RANGE.fullmatch(headers.get("content-range", "").strip())
    return int(match.group(1)) if match else None


class PrinterGCodeDownloader:
    """
    Per-slot filament data from the G-code the printer serves back.

    fetch_filament_data returns the same payload shape as the proxy's
    ``GET /api/filament``, so both sources fill the sensors the same way.
    Subclasses implement _read_ends for their printer's HTTP endpoint.
    """

    def __init__(self, host: str, client: httpx.AsyncClient, *, port: int) -> None:
        """
        Initialize with the printer's address and an HTTP client.

        Arguments:
            host: The printer's IP address or host name.
            client: Home Assistant's shared httpx client.
            port: The printer's HTTP port.

        """
        self._host = host
        self._client = client
        self._port = port

    async def fetch_filament_data(
        self, filename: str, *, stopped_at_layer: int | None = None
    ) -> dict[str, Any] | None:
        """
        Download the ends of ``filename`` and parse its filament usage.

        Returns None when the file cannot be read, so a later try may work, and
        an empty dict when it was read but has no per-slot usage lines. Never
        raises: a failed read leaves the per-slot sensors empty.

        Arguments:
            filename: The file name the printer reports for the current print.
            stopped_at_layer: For a print that stopped before the end, the last
                layer it reached: the whole file is replayed and the per-slot
                figures become what was used by then.

        """
        started = time.monotonic()
        replay = ExtrusionReplay() if stopped_at_layer is not None else None
        try:
            async with asyncio.timeout(DOWNLOAD_TOTAL_SECONDS):
                ends = await self._read_ends(filename, replay)
        except (
            TimeoutError,
            OSError,
            ValueError,
            httpx.HTTPError,
            httpx.InvalidURL,
            httpx.StreamError,
        ) as error:
            _LOGGER.debug(
                "Could not read G-code %s from %s: %r", filename, self._host, error
            )
            return None
        if ends is None:
            return None
        _LOGGER.debug(
            "Read G-code %s from %s (%d bytes) in %.1f s",
            filename,
            self._host,
            ends.file_size,
            time.monotonic() - started,
        )
        metadata = parse_gcode(
            ends.head,
            ends.tail,
            tail_starts_mid_file=ends.file_size > len(ends.tail),
        )
        # The bare name, as the proxy reports it: SDCP status reports the
        # storage path (/local/<name>), the CC2 the name alone.
        payload = build_filament_payload(metadata, filename.rsplit("/", 1)[-1])
        if payload is None:
            # Info rather than debug: this is the one trace of a print whose
            # per-slot sensors stay empty, and it is logged once per print.
            _LOGGER.info(
                "G-code %s has no per-slot filament usage lines in its last %d KB;"
                " its per-slot sensors stay empty",
                filename,
                TAIL_SIZE // 1024,
            )
            return {}
        if replay is not None and stopped_at_layer is not None:
            _apply_stop(payload["filament"], replay, stopped_at_layer)
        return payload

    async def _read_ends(
        self, filename: str, replay: ExtrusionReplay | None
    ) -> GCodeEnds | None:
        """
        Read the two ends of ``filename``; None when the printer refuses.

        With ``replay``, the whole file is streamed through it.
        """
        raise NotImplementedError


class CC2GCodeDownloader(PrinterGCodeDownloader):
    """Read G-code from a Centauri Carbon 2: ``GET /download``, whole file."""

    def __init__(
        self,
        host: str,
        token: str,
        client: httpx.AsyncClient,
        *,
        port: int = CC2_HTTP_PORT,
    ) -> None:
        """
        Initialize for one printer.

        Arguments:
            host: The printer's IP address. Not the forward proxy, which
                relays HTTP with aiohttp and so cannot pass this reply on.
            token: The HTTP token, as for uploads: the access code, or "123456"
                when none is set.
            client: Home Assistant's shared httpx client.
            port: The printer's HTTP port.

        """
        super().__init__(host, client, port=port)
        self._token = token

    async def _read_ends(
        self, filename: str, replay: ExtrusionReplay | None
    ) -> GCodeEnds | None:
        """Stream the whole file (the CC2 ignores Range), keeping its ends."""
        # Fully percent-encoded: the form verified on the printer for names
        # with spaces, parentheses, "+", "&" and ",".
        url = (
            f"http://{self._host}:{self._port}/download"
            f"?X-Token={quote(self._token, safe='')}"
            f"&file_name={quote(filename, safe='')}"
        )
        async with self._client.stream(
            "GET", url, timeout=DOWNLOAD_TIMEOUT
        ) as response:
            if response.status_code != HTTPStatus.OK:
                _LOGGER.debug(
                    "CC2 %s answered %s for G-code %s",
                    self._host,
                    response.status_code,
                    filename,
                )
                return None
            return await _read_ends_of_body(response, replay)


class SdcpGCodeDownloader(PrinterGCodeDownloader):
    """Read G-code from an SDCP printer: ``GET /local/<name>``, two ranges."""

    def __init__(
        self, host: str, client: httpx.AsyncClient, *, port: int = WEBSOCKET_PORT
    ) -> None:
        """
        Initialize for one printer.

        Arguments:
            host: The printer's IP address.
            client: Home Assistant's shared httpx client.
            port: The printer's HTTP port (the SDCP WebSocket port).

        """
        super().__init__(host, client, port=port)

    def _file_url(self, filename: str) -> str:
        """Build the URL of a file in the printer's storage."""
        # SDCP status reports the storage path, e.g. "/local/name.gcode"; a
        # bare name is taken to be in local storage.
        path = filename if filename.startswith("/") else f"/local/{filename}"
        encoded = "/".join(quote(segment, safe="") for segment in path.split("/"))
        return f"http://{self._host}:{self._port}{encoded}"

    async def _read_ends(
        self, filename: str, replay: ExtrusionReplay | None
    ) -> GCodeEnds | None:
        """Read the first HEAD_SIZE bytes, then the last TAIL_SIZE bytes."""
        url = self._file_url(filename)
        if replay is not None:
            return await self._read_whole(url, filename, replay)
        return await self._read_ranges(url, filename)

    async def _read_ranges(self, url: str, filename: str) -> GCodeEnds | None:
        """Read the two ends with two explicit byte ranges."""
        async with self._client.stream(
            "GET",
            url,
            headers={"Range": f"bytes=0-{HEAD_SIZE - 1}"},
            timeout=DOWNLOAD_TIMEOUT,
        ) as response:
            if response.status_code == HTTPStatus.OK:
                # The range was ignored: the whole file is coming.
                return await _read_ends_of_body(response)
            if response.status_code != HTTPStatus.PARTIAL_CONTENT:
                _LOGGER.debug(
                    "%s answered %s for G-code %s",
                    self._host,
                    response.status_code,
                    filename,
                )
                return None
            file_size = _file_size(response.headers)
            head = (await _read_ends_of_body(response)).head
        if file_size is None:
            _LOGGER.debug("%s sent no usable Content-Range for %s", self._host, url)
            return None
        if file_size <= len(head):
            return GCodeEnds(head, head, file_size)

        # An explicit first-last range: this firmware answers a suffix range
        # (bytes=-N) with the whole file.
        tail_start = max(file_size - TAIL_SIZE, 0)
        async with self._client.stream(
            "GET",
            url,
            headers={"Range": f"bytes={tail_start}-{file_size - 1}"},
            timeout=DOWNLOAD_TIMEOUT,
        ) as response:
            if response.status_code != HTTPStatus.PARTIAL_CONTENT:
                _LOGGER.debug(
                    "%s answered %s for the end of G-code %s",
                    self._host,
                    response.status_code,
                    filename,
                )
                return None
            tail = (await _read_ends_of_body(response)).tail
        return GCodeEnds(head, tail, file_size)

    async def _read_whole(
        self, url: str, filename: str, replay: ExtrusionReplay
    ) -> GCodeEnds | None:
        """Stream the whole file through ``replay``, keeping its ends."""
        async with self._client.stream(
            "GET", url, timeout=DOWNLOAD_TIMEOUT
        ) as response:
            if response.status_code != HTTPStatus.OK:
                _LOGGER.debug(
                    "%s answered %s for G-code %s",
                    self._host,
                    response.status_code,
                    filename,
                )
                return None
            return await _read_ends_of_body(response, replay)
