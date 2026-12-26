"""Tests for Jupiter 2 file upload."""

from __future__ import annotations

import os
import tempfile
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from custom_components.elegoo_printer.jupiter2.const import (
    JUPITER_UPLOAD_CHUNK_SIZE,
)
from custom_components.elegoo_printer.jupiter2.upload import upload_file
from custom_components.elegoo_printer.sdcp.exceptions import (
    ElegooPrinterConnectionError,
)


def _make_fake_session(responses: list[dict] | None = None) -> MagicMock:
    """Create a fake aiohttp session with scripted responses."""
    session = MagicMock()

    if responses is None:
        responses = [
            {"status": 200, "body": "{}"},  # upload start
            {"status": 200, "body": '{"Upload complete": true}'},  # chunk 1
        ]

    call_count = 0

    def _post_side_effect(url, **kwargs):
        nonlocal call_count
        resp = responses[min(call_count, len(responses) - 1)]
        call_count += 1

        class FakeResponse:
            def __init__(self, status: int, body: str):
                self.status = status
                self._body = body

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def text(self):
                return self._body

        return FakeResponse(resp["status"], resp["body"])

    session.post = _post_side_effect
    return session


class TestUploadFile:
    """Test the upload_file function."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("start_error", "expected_error"),
        [
            (TimeoutError("start reply lost"), TimeoutError),
            (
                aiohttp.ServerDisconnectedError("start reply lost"),
                ElegooPrinterConnectionError,
            ),
        ],
    )
    @pytest.mark.parametrize("stop_fails", [False, True])
    async def test_upload_aborts_when_start_reply_is_lost(
        self, tmp_path, start_error, expected_error, stop_fails
    ):
        """An uncertain start is aborted without masking the original failure."""
        path = tmp_path / "test.ctb"
        path.write_bytes(b"test-data")
        start_response = MagicMock()
        start_response.__aenter__ = AsyncMock(side_effect=start_error)
        stop_response = MagicMock()
        stop_response.__aenter__ = AsyncMock(
            side_effect=TimeoutError("stop reply lost") if stop_fails else None
        )
        session = MagicMock()
        session.post.side_effect = [start_response, stop_response]

        with pytest.raises(expected_error) as raised:
            await upload_file(
                session,
                "http://192.168.1.100:8080",
                "api-key",
                str(path),
                "test.ctb",
            )

        assert raised.value is start_error or raised.value.__cause__ is start_error
        assert [call.args[0] for call in session.post.call_args_list] == [
            "http://192.168.1.100:8080/api/upload/start",
            "http://192.168.1.100:8080/api/upload/stop",
        ]
        assert session.post.call_args.kwargs["headers"]["x-api-key"] == "api-key"
        stop_response.__aenter__.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_upload_success_single_chunk(self):
        """A small file (one chunk) uploads successfully."""
        # Create a temp file
        with tempfile.NamedTemporaryFile(suffix=".ctb", delete=False) as f:
            f.write(b"test-data")
            path = f.name

        try:
            session = _make_fake_session(
                responses=[
                    {"status": 200, "body": "{}"},  # upload start
                    {"status": 200, "body": '{"Upload complete": true}'},  # chunk 1
                ]
            )
            size = await upload_file(
                session, "http://192.168.1.100:8080", "api-key", path, "test.ctb"
            )
            assert size == 9
        finally:
            os.unlink(path)

    @pytest.mark.asyncio
    async def test_upload_success_multiple_chunks(self):
        """A file larger than 5MiB uploads in multiple chunks."""
        # Create a temp file slightly larger than one chunk
        data = b"x" * (JUPITER_UPLOAD_CHUNK_SIZE + 100)
        with tempfile.NamedTemporaryFile(suffix=".ctb", delete=False) as f:
            f.write(data)
            path = f.name

        try:
            # 2 chunks: start + chunk1 + chunk2
            responses = [
                {"status": 200, "body": "{}"},  # upload start
                {"status": 200, "body": "{}"},  # chunk 1
                {"status": 200, "body": '{"Upload complete": true}'},  # chunk 2
            ]
            call_count = 0

            def _post(url, **kwargs):
                nonlocal call_count
                resp = responses[min(call_count, len(responses) - 1)]
                call_count += 1

                class FakeResponse:
                    def __init__(self, status, body):
                        self.status = status
                        self._body = body

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *args):
                        return False

                    async def text(self):
                        return self._body

                return FakeResponse(resp["status"], resp["body"])

            session = MagicMock()
            session.post = _post
            size = await upload_file(
                session, "http://192.168.1.100:8080", "api-key", path, "big.ctb"
            )
            assert size == len(data)
            # Verify 3 POST calls: start + 2 chunks
            assert call_count == 3
        finally:
            os.unlink(path)

    @pytest.mark.asyncio
    async def test_upload_empty_file_fails(self):
        """An empty file is rejected."""
        with tempfile.NamedTemporaryFile(suffix=".ctb", delete=False) as f:
            path = f.name

        try:
            session = _make_fake_session()
            with pytest.raises(ElegooPrinterConnectionError, match="empty"):
                await upload_file(
                    session, "http://192.168.1.100:8080", "api-key", path, "empty.ctb"
                )
        finally:
            os.unlink(path)

    @pytest.mark.asyncio
    async def test_upload_missing_file_fails(self):
        """A non-existent file is rejected."""
        session = _make_fake_session()
        with pytest.raises(ElegooPrinterConnectionError, match="not found"):
            await upload_file(
                session,
                "http://192.168.1.100:8080",
                "api-key",
                "/nonexistent/file.ctb",
                "missing.ctb",
            )

    @pytest.mark.asyncio
    async def test_upload_no_completion_fails(self):
        """A final chunk without 'Upload complete' is a failure."""
        with tempfile.NamedTemporaryFile(suffix=".ctb", delete=False) as f:
            f.write(b"test-data")
            path = f.name

        try:
            session = _make_fake_session(
                responses=[
                    {"status": 200, "body": "{}"},  # upload start
                    {"status": 200, "body": "{}"},  # chunk 1 - no completion
                ]
            )
            with pytest.raises(ElegooPrinterConnectionError, match="did not confirm"):
                await upload_file(
                    session, "http://192.168.1.100:8080", "api-key", path, "test.ctb"
                )
        finally:
            os.unlink(path)

    @pytest.mark.asyncio
    async def test_upload_http_error_fails(self):
        """An HTTP error during chunk upload is a failure."""
        with tempfile.NamedTemporaryFile(suffix=".ctb", delete=False) as f:
            f.write(b"test-data")
            path = f.name

        try:
            session = _make_fake_session(
                responses=[
                    {"status": 200, "body": "{}"},  # upload start
                    {"status": 500, "body": "internal error"},  # chunk 1 fails
                ]
            )
            with pytest.raises(ElegooPrinterConnectionError, match="HTTP 500"):
                await upload_file(
                    session, "http://192.168.1.100:8080", "api-key", path, "test.ctb"
                )
        finally:
            os.unlink(path)

    @pytest.mark.asyncio
    async def test_upload_stops_on_failure(self):
        """When a chunk fails, /api/upload/stop is called."""
        with tempfile.NamedTemporaryFile(suffix=".ctb", delete=False) as f:
            f.write(b"test-data")
            path = f.name

        try:
            call_count = 0

            def _post(url, **kwargs):
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    # upload start
                    class FakeResp:
                        status = 200

                        async def __aenter__(self):
                            return self

                        async def __aexit__(self, *a):
                            return False

                        async def text(self):
                            return "{}"

                    return FakeResp()
                if call_count == 2:
                    # chunk fails
                    class FakeResp:
                        status = 500

                        async def __aenter__(self):
                            return self

                        async def __aexit__(self, *a):
                            return False

                        async def text(self):
                            return "error"

                    return FakeResp()

                # upload stop
                class FakeResp:
                    status = 200

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *a):
                        return False

                    async def text(self):
                        return "{}"

                return FakeResp()

            session = MagicMock()
            session.post = _post
            with pytest.raises(ElegooPrinterConnectionError):
                await upload_file(
                    session, "http://192.168.1.100:8080", "api-key", path, "test.ctb"
                )
            # stop should have been called (3rd call: start, chunk, stop)
            assert call_count >= 3
        finally:
            os.unlink(path)

    @pytest.mark.asyncio
    async def test_upload_sends_correct_headers(self):
        """Verify the upload request carries the correct headers."""
        with tempfile.NamedTemporaryFile(suffix=".ctb", delete=False) as f:
            f.write(b"test-data")
            path = f.name

        try:
            captured_headers = {}
            call_count = 0

            def _post(url, **kwargs):
                nonlocal call_count
                call_count += 1
                if call_count == 2:  # chunk upload
                    captured_headers.update(kwargs.get("headers", {}))

                class FakeResp:
                    status = 200

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *a):
                        return False

                    async def text(self):
                        return '{"Upload complete": true}' if call_count == 2 else "{}"

                return FakeResp()

            session = MagicMock()
            session.post = _post
            await upload_file(
                session, "http://192.168.1.100:8080", "api-key-123", path, "test.ctb"
            )

            assert captured_headers["file_md5"]  # non-empty
            assert captured_headers["file_size"] == "9"
            assert captured_headers["chunk_index"] == "1"
            assert captured_headers["total_chunks"] == "1"
            assert captured_headers["file_name"] == "test.ctb"
            assert captured_headers["x-api-key"] == "api-key-123"
        finally:
            os.unlink(path)
