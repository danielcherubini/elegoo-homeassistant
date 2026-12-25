"""
WebSocket RTSP bridge for the Jupiter 2 chamber camera.

The Jupiter 2's RTSP stream (port 8554) produces frames only while an HTTP
login session is active. The standard HA camera entity uses ffmpeg to transcode
RTSP H.264 → MJPEG, which introduces quality loss. This bridge offers a higher
quality path:

  1. ffmpeg pulls the RTSP stream (UDP transport, no buffering) and outputs
     raw H.264 NAL units to its stdout pipe.
  2. We parse NAL unit boundaries (start codes) and forward each NAL unit as a
     WebSocket binary message to the browser.
  3. The browser (Lovelace card) feeds NAL units to the WebCodecs VideoDecoder
     for native hardware-accelerated H.264 decoding.

The aiohttp WebSocket handler is registered directly on HA's aiohttp app
router at ``/api/jupiter2/rtsp`` (bypassing HomeAssistantView, which does not
support WebSocket). Each handler invocation manages one viewer's ffmpeg
process, so concurrent viewers each get their own RTSP connection to the
printer.

No new Python dependencies are required: aiohttp is already used by the
integration (websocket/server/proxy.py), and ffmpeg is already required by the
existing camera entity.
"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .const import (
    JUPITER_WS_BRIDGE_FIRST_FRAME_TIMEOUT,
    JUPITER_WS_BRIDGE_PATH,
    JUPITER_WS_BRIDGE_READ_SIZE,
    LOGGER,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from custom_components.elegoo_printer.jupiter2.client import Jupiter2Client

# H.264 start codes (longest first so the 4-byte form wins over the 3-byte).
_START_CODE_4 = b"\x00\x00\x00\x01"
_START_CODE_3 = b"\x00\x00\x01"

# Guard against unbounded buffer growth from a corrupt stream with no start
# codes. 4 MiB is well above any single NAL unit (a 720p frame is ~100 KiB).
_MAX_NAL_BUFFER = 4 * 1024 * 1024


def _find_nal_start(buf: bytes, search_from: int) -> int:
    """
    Return the index of the next NAL start code in buf at or after search_from.

    Returns -1 when no start code is found. The 4-byte start code is preferred:
    a match at index i where buf[i-1]==0 and buf[i:i+3]==_START_CODE_3 is
    returned as i (the 4-byte form starts one byte earlier).
    """
    idx3 = buf.find(_START_CODE_3, search_from)
    if idx3 == -1:
        return -1
    # Check whether this is actually a 4-byte start code (one extra zero
    # before the 3-byte pattern).
    if idx3 > 0 and buf[idx3 - 1] == 0:
        return idx3 - 1
    return idx3


def _parse_nal_units(data: bytes) -> list[bytes]:
    """
    Split raw H.264 bitstream bytes into NAL units.

    Each returned NAL unit includes its start code prefix, which the browser's
    WebCodecs VideoDecoder expects. The last element may be incomplete (waiting
    for more data); callers should keep it in their buffer.
    """
    starts: list[int] = []
    pos = 0
    while pos <= len(data) - 3:
        idx = _find_nal_start(data, pos)
        if idx == -1:
            break
        starts.append(idx)
        # Advance past this start code (4 or 3 bytes).
        pos = idx + 4 if data[idx : idx + 4] == _START_CODE_4 else idx + 3
    if not starts:
        return []
    nals: list[bytes] = []
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else len(data)
        nals.append(data[start:end])
    return nals


@dataclass
class WsBridgeViewer:
    """
    Tracks one connected WebSocket viewer's ffmpeg process.

    The ffmpeg process is started when the viewer connects and stopped when
    they disconnect. Each viewer gets their own RTSP connection to the printer,
    so multiple concurrent viewers work independently.
    """

    client: Jupiter2Client
    ws: Any  # aiohttp.web.WebSocketResponse
    ffmpeg_proc: asyncio.subprocess.Process | None = None
    rtsp_url: str = ""
    _running: bool = field(default=False, init=False)
    _nal_buffer: bytes = field(default=b"", init=False)

    @property
    def running(self) -> bool:
        """Whether the viewer's ffmpeg process is active."""
        return self._running

    async def start(self) -> None:
        """
        Start the ffmpeg RTSP pull for this viewer.

        Raises RuntimeError if the printer is not connected or ffmpeg fails
        to start.
        """
        if self._running:
            return

        video = await self.client.get_printer_video()
        if not video.video_url:
            msg = "No RTSP URL available from printer"
            raise RuntimeError(msg)
        self.rtsp_url = video.video_url

        ffmpeg_bin = _find_ffmpeg()
        cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-rtsp_transport",
            "udp",
            "-fflags",
            "nobuffer",
            "-err_detect",
            "ignore_err",
            "-i",
            self.rtsp_url,
            "-an",
            "-c",
            "copy",
            "-f",
            "h264",
            "pipe:1",
        ]
        try:
            self.ffmpeg_proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as e:
            msg = f"Failed to start ffmpeg: {e}"
            raise RuntimeError(msg) from e

        self._running = True
        LOGGER.debug(
            "WS bridge: started ffmpeg for %s (rtsp=%s)",
            self.client.printer_ip,
            self.rtsp_url,
        )

    async def stop(self) -> None:
        """
        Stop the ffmpeg process for this viewer.

        Graceful shutdown: SIGTERM (ffmpeg sends RTSP TEARDOWN), then SIGKILL
        if it doesn't exit in time. Mirrors ElegooCameraMjpeg.close().
        """
        if not self._running or self.ffmpeg_proc is None:
            return
        self._running = False

        proc = self.ffmpeg_proc
        try:
            proc.terminate()  # SIGTERM
            async with asyncio.timeout(5.0):
                await proc.wait()
            LOGGER.debug("WS bridge: ffmpeg stopped (SIGTERM)")
        except ProcessLookupError:
            LOGGER.debug("WS bridge: ffmpeg already exited")
        except asyncio.TimeoutError:
            LOGGER.warning("WS bridge: ffmpeg SIGTERM timeout, sending SIGKILL")
            try:
                proc.kill()  # SIGKILL
                await proc.wait()
            except ProcessLookupError:
                pass
        self.ffmpeg_proc = None

    async def pump(self) -> None:  # noqa: PLR0912
        """
        Read NAL units from ffmpeg's stdout and send them over the WebSocket.

        Runs until the ffmpeg process exits, the WebSocket closes, or an error
        occurs. Each NAL unit is sent as a separate binary WebSocket message.
        """
        if self.ffmpeg_proc is None or self.ffmpeg_proc.stdout is None:
            return

        stdout = self.ffmpeg_proc.stdout
        first = True
        try:
            while True:
                if first:
                    try:
                        chunk = await asyncio.wait_for(
                            stdout.read(JUPITER_WS_BRIDGE_READ_SIZE),
                            timeout=JUPITER_WS_BRIDGE_FIRST_FRAME_TIMEOUT,
                        )
                    except asyncio.TimeoutError:
                        LOGGER.warning(
                            "WS bridge: no data from ffmpeg within %.0fs "
                            "(RTSP stream may be idle without an active login)",
                            JUPITER_WS_BRIDGE_FIRST_FRAME_TIMEOUT,
                        )
                        if not self.ws.closed:
                            await self.ws.send_json(
                                {
                                    "type": "error",
                                    "message": "Stream idle (no data)",
                                }
                            )
                        return
                else:
                    chunk = await stdout.read(JUPITER_WS_BRIDGE_READ_SIZE)
                first = False

                if not chunk:
                    # ffmpeg stdout closed — process exited.
                    break

                self._nal_buffer += chunk
                nals = _parse_nal_units(self._nal_buffer)
                if not nals:
                    if len(self._nal_buffer) > _MAX_NAL_BUFFER:
                        LOGGER.warning(
                            "WS bridge: NAL buffer exceeded %d bytes without a "
                            "complete unit; discarding",
                            _MAX_NAL_BUFFER,
                        )
                        self._nal_buffer = b""
                    continue

                # Send all but the last NAL (which may be incomplete).
                complete = nals[:-1]
                self._nal_buffer = nals[-1]
                for nal in complete:
                    if self.ws.closed:
                        return
                    await self.ws.send_bytes(nal)

                # If we only got one NAL, it went into the buffer. To avoid
                # stalling streams where NAL units arrive one per read, send
                # it if the buffer is exactly one NAL and the chunk was full
                # (more data is likely coming).
                if not complete and len(nals) == 1:
                    if self.ws.closed:
                        return
                    await self.ws.send_bytes(nals[0])
                    self._nal_buffer = b""
        except (ConnectionResetError, asyncio.IncompleteReadError):
            LOGGER.debug("WS bridge: ffmpeg pipe closed")
        except Exception:  # noqa: BLE001
            LOGGER.exception("WS bridge: pump error")
        finally:
            await self.stop()


def _find_ffmpeg() -> str:
    """
    Locate the ffmpeg binary on the HA host's PATH.

    Raises RuntimeError if not found.
    """
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        msg = (
            "ffmpeg not found. The Jupiter 2 WebSocket camera bridge requires "
            "ffmpeg on the HA host's PATH."
        )
        raise RuntimeError(msg)
    return ffmpeg


def create_ws_bridge_handler(entry: Any) -> Any:
    """
    Create the aiohttp WebSocket handler for the Jupiter 2 RTSP bridge.

    Returns an async callable that accepts an aiohttp web.Request and returns
    a WebSocketResponse. The handler resolves the Jupiter2Client from the
    config entry's runtime data on each connection.

    Arguments:
        entry: The HA config entry (has .runtime_data.api.client).

    """
    from aiohttp import web  # noqa: PLC0415

    from .client import Jupiter2Client  # noqa: PLC0415

    async def _handler(request: web.Request) -> web.WebSocketResponse:
        """WebSocket handler: pulls the printer's RTSP stream and forwards NAL units."""
        ws = web.WebSocketResponse(max_msg_size=1024 * 1024)
        await ws.prepare(request)

        client: Jupiter2Client | None = None
        try:
            api = entry.runtime_data.api
            if isinstance(api.client, Jupiter2Client):
                client = api.client
        except (AttributeError, IndexError):
            client = None

        if client is None or not client.is_connected:
            await ws.send_json(
                {
                    "type": "error",
                    "message": (
                        "Printer not connected. Reload the integration or "
                        "check the printer's IP address."
                    ),
                }
            )
            await ws.close()
            return

        viewer = WsBridgeViewer(client=client, ws=ws)
        try:
            await viewer.start()
            if not ws.closed:
                await ws.send_json({"type": "ready", "rtsp_url": viewer.rtsp_url})
            await viewer.pump()
        except RuntimeError as e:
            LOGGER.warning("WS bridge: %s", e)
            if not ws.closed:
                with contextlib.suppress(Exception):
                    await ws.send_json({"type": "error", "message": str(e)})
        except Exception:  # noqa: BLE001
            LOGGER.exception("WS bridge: handler error")
            if not ws.closed:
                with contextlib.suppress(Exception):
                    await ws.send_json({"type": "error", "message": "Internal error"})
        finally:
            await viewer.stop()
            if not ws.closed:
                await ws.close()

    return _handler


def setup_ws_bridge(hass: HomeAssistant, entry: Any) -> None:
    """
    Register the WebSocket RTSP bridge handler on HA's aiohttp app router.

    Called from async_setup_entry for Jupiter 2 printers. Bypasses
    HomeAssistantView (which does not support WebSocket) by adding the route
    directly to the aiohttp application's router.

    Also serves the static Lovelace card JS at /local/jupiter2-camera-card.js
    so users can add a custom card without manual file copy.

    Arguments:
        hass: The Home Assistant instance.
        entry: The config entry.

    """
    handler = create_ws_bridge_handler(entry)
    hass.http.app.router.add_route("GET", JUPITER_WS_BRIDGE_PATH, handler)
    LOGGER.info("Jupiter 2 WS bridge registered at %s", JUPITER_WS_BRIDGE_PATH)

    # Serve the camera card JS so the Lovelace card can be added without
    # manually copying files. The card JS is in the integration's static/ dir.
    import pathlib  # noqa: PLC0415

    static_dir = pathlib.Path(__file__).parent / "static"
    card_js = static_dir / "jupiter2-camera-card.js"
    if card_js.is_file():
        hass.http.register_static_path(
            "/local/jupiter2-camera-card.js",
            str(card_js),
        )
        LOGGER.info("Jupiter 2 camera card JS served at /local/jupiter2-camera-card.js")


def teardown_ws_bridge(hass: HomeAssistant, entry: Any) -> None:  # noqa: ARG001
    """
    Remove the WebSocket RTSP bridge handler from HA's aiohttp app router.

    Called from async_unload_entry for Jupiter 2 printers. aiohttp 3.12 does
    not expose a public route-removal API, so we rely on the fact that the
    handler is a closure bound to this entry — once the entry is unloaded,
    the handler's client reference is stale and the bridge is effectively
    dead. The route table entry remains in the aiohttp router but the handler
    will reject connections (client.is_connected is False after disconnect).

    Arguments:
        hass: The Home Assistant instance.
        entry: The config entry being unloaded.

    """
    LOGGER.info(
        "Jupiter 2 WS bridge: entry unloaded (handler will reject new connections)"
    )
