"""Unit tests for the Jupiter 2 WebSocket RTSP bridge."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.elegoo_printer.jupiter2.ws_bridge import (
    WsBridgeViewer,
    _find_nal_start,
    _parse_nal_units,
    create_ws_bridge_handler,
)


class TestFindNalStart:
    """Tests for _find_nal_start."""

    def test_4byte_start_code(self):
        buf = b"\x00\x00\x00\x01\x67\x42\x00\x0a"
        assert _find_nal_start(buf, 0) == 0

    def test_3byte_start_code(self):
        # 3-byte start code: the preceding byte must NOT be zero.
        # buf[2:5] = \x00\x00\x01, buf[1] = \x42 → returns 2.
        buf = b"\x67\x42\x00\x00\x01\x68\xce\x3c"
        assert _find_nal_start(buf, 0) == 2

    def test_4byte_preferred_over_3byte(self):
        # 4-byte start at 0: buf[0:4] = \x00\x00\x00\x01 → returns 0.
        # Then 3-byte start at 8: buf[8:11] = \x00\x00\x01, buf[7] = \x0a → returns 8.
        buf = b"\x00\x00\x00\x01\x67\x42\x00\x0a\x00\x00\x01\x68\xce\x3c"
        assert _find_nal_start(buf, 0) == 0
        assert _find_nal_start(buf, 4) == 8

    def test_no_start_code(self):
        buf = b"\x67\x42\x00\x0a\x68\xce\x3c"
        assert _find_nal_start(buf, 0) == -1

    def test_search_from_offset(self):
        buf = b"\x00\x00\x00\x01\x67\x00\x00\x01\x68"
        assert _find_nal_start(buf, 0) == 0
        assert _find_nal_start(buf, 4) == 5

    def test_empty_buffer(self):
        assert _find_nal_start(b"", 0) == -1


class TestParseNalUnits:
    """Tests for _parse_nal_units."""

    def test_single_nal(self):
        data = b"\x00\x00\x00\x01\x67\x42\x00\x0a\x80"
        nals = _parse_nal_units(data)
        assert len(nals) == 1
        assert nals[0] == data

    def test_two_nals(self):
        nal1 = b"\x00\x00\x00\x01\x67\x42\x00\x0a"
        nal2 = b"\x00\x00\x00\x01\x68\xce\x3c\x80"
        data = nal1 + nal2
        nals = _parse_nal_units(data)
        assert len(nals) == 2
        assert nals[0] == nal1
        assert nals[1] == nal2

    def test_mixed_start_codes(self):
        nal1 = b"\x00\x00\x00\x01\x67\x42\x00\x0a"  # 4-byte
        nal2 = b"\x00\x00\x01\x68\xce\x3c\x80"  # 3-byte
        data = nal1 + nal2
        nals = _parse_nal_units(data)
        assert len(nals) == 2
        assert nals[0] == nal1
        assert nals[1] == nal2

    def test_incomplete_last_nal(self):
        # Only one start code, data continues — should be one NAL (incomplete).
        data = b"\x00\x00\x00\x01\x67\x42\x00\x0a\x80"
        nals = _parse_nal_units(data)
        assert len(nals) == 1

    def test_empty_data(self):
        assert _parse_nal_units(b"") == []

    def test_no_start_codes(self):
        assert _parse_nal_units(b"\x67\x42\x00\x0a") == []

    def test_three_nals(self):
        nal1 = b"\x00\x00\x00\x01\x67\x42\x00\x0a"
        nal2 = b"\x00\x00\x00\x01\x68\xce\x3c\x80"
        nal3 = b"\x00\x00\x00\x01\x65\x88\x84\x00"
        data = nal1 + nal2 + nal3
        nals = _parse_nal_units(data)
        assert len(nals) == 3
        assert nals[0] == nal1
        assert nals[1] == nal2
        assert nals[2] == nal3


class TestWsBridgeViewer:
    """Tests for WsBridgeViewer lifecycle."""

    def _make_viewer(self):
        client = MagicMock()
        client.printer_ip = "192.168.1.100"
        video = MagicMock()
        video.video_url = "rtsp://192.168.1.100:8554/camera"
        client.get_printer_video = AsyncMock(return_value=video)
        ws = MagicMock()
        ws.closed = False
        ws.send_json = AsyncMock()
        ws.send_bytes = AsyncMock()
        return WsBridgeViewer(client=client, ws=ws)

    @patch("custom_components.elegoo_printer.jupiter2.ws_bridge._find_ffmpeg")
    @patch("asyncio.create_subprocess_exec")
    async def test_start_stops_ffmpeg(self, mock_create, mock_ffmpeg):
        mock_ffmpeg.return_value = "/usr/bin/ffmpeg"
        proc = MagicMock()
        proc.wait = AsyncMock()
        mock_create.return_value = proc
        viewer = self._make_viewer()
        await viewer.start()
        assert viewer.running
        assert viewer.rtsp_url == "rtsp://192.168.1.100:8554/camera"
        mock_create.assert_called_once()
        args = mock_create.call_args[0]
        assert "/usr/bin/ffmpeg" in args
        assert "rtsp://192.168.1.100:8554/camera" in args
        assert "-rtsp_transport" in args
        assert "udp" in args
        await viewer.stop()
        assert not viewer.running
        proc.terminate.assert_called_once()

    @patch("custom_components.elegoo_printer.jupiter2.ws_bridge._find_ffmpeg")
    async def test_start_no_url_raises(self, mock_ffmpeg):
        client = MagicMock()
        client.printer_ip = "192.168.1.100"
        video = MagicMock()
        video.video_url = ""
        client.get_printer_video = AsyncMock(return_value=video)
        ws = MagicMock()
        viewer = WsBridgeViewer(client=client, ws=ws)
        mock_ffmpeg.return_value = "/usr/bin/ffmpeg"
        with pytest.raises(RuntimeError, match="No RTSP URL"):
            await viewer.start()

    async def test_stop_without_start(self):
        viewer = self._make_viewer()
        await viewer.stop()
        assert not viewer.running


class TestCreateWsBridgeHandler:
    """Tests for create_ws_bridge_handler."""

    def test_handler_returns_coroutine(self):
        entry = MagicMock()
        handler = create_ws_bridge_handler(entry)
        assert callable(handler)
