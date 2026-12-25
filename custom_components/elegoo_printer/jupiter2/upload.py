"""
HTTP upload of a resin file to a Jupiter 2.

Mirrors what the Lychee Slicer's WifiElegoo5Printer.sendFile() does:
MD5 of the whole file, 5 MiB multipart chunks to /api/files/internal
with file_md5/file_size/chunk_size/file_name/chunk_index/total_chunks
headers and the x-api-key auth header, and "Upload complete": true in
the final response.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

import aiohttp

from custom_components.elegoo_printer.sdcp.exceptions import (
    ElegooPrinterConnectionError,
)

from .const import (
    JUPITER_HEADER_API_KEY,
    JUPITER_ROUTE_UPLOAD_CHUNK,
    JUPITER_ROUTE_UPLOAD_START,
    JUPITER_ROUTE_UPLOAD_STOP,
    JUPITER_UPLOAD_CHUNK_SIZE,
    JUPITER_UPLOAD_START_TIMEOUT,
)

_LOGGER = logging.getLogger(__name__)
USER_AGENT = "elegoo-homeassistant"
CHUNK_TIMEOUT = aiohttp.ClientTimeout(
    sock_connect=10, sock_read=JUPITER_UPLOAD_START_TIMEOUT
)
HTTP_OK = 200


def _md5_and_size_of_file(path: str) -> tuple[str, int]:
    """
    Compute the MD5 and size of a local file, reading in chunks.

    Blocking: run in an executor.
    """
    digest = hashlib.md5(usedforsecurity=False)
    size = 0
    with Path(path).open("rb") as fh:
        while chunk := fh.read(JUPITER_UPLOAD_CHUNK_SIZE):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _read_chunk_blocking(path: str, offset: int, size: int) -> bytes:
    """Read one chunk from the local file. Blocking: run in an executor."""
    with Path(path).open("rb") as fh:
        fh.seek(offset)
        return fh.read(size)


async def _upload_start(
    session: aiohttp.ClientSession,
    base_url: str,
    api_key: str,
) -> None:
    """POST /api/upload/start to begin the transfer session."""
    url = f"{base_url}{JUPITER_ROUTE_UPLOAD_START}"
    headers = {JUPITER_HEADER_API_KEY: api_key, "User-Agent": USER_AGENT}
    try:
        async with session.post(
            url, headers=headers, timeout=CHUNK_TIMEOUT
        ) as response:
            if response.status != HTTP_OK:
                msg = f"Upload start failed: HTTP {response.status}"
                raise ElegooPrinterConnectionError(msg)
    except aiohttp.ClientError as err:
        msg = f"Upload start request failed: {err!r}"
        raise ElegooPrinterConnectionError(msg) from err


async def _upload_stop(
    session: aiohttp.ClientSession,
    base_url: str,
    api_key: str,
) -> None:
    """POST /api/upload/stop (best-effort abort on failure)."""
    url = f"{base_url}{JUPITER_ROUTE_UPLOAD_STOP}"
    headers = {JUPITER_HEADER_API_KEY: api_key, "User-Agent": USER_AGENT}
    try:
        async with session.post(url, headers=headers, timeout=CHUNK_TIMEOUT) as _:
            pass
    except (aiohttp.ClientError, OSError) as err:
        _LOGGER.debug("Upload stop request failed (best-effort): %r", err)


async def upload_file(  # noqa: PLR0913
    session: aiohttp.ClientSession,
    base_url: str,
    api_key: str,
    path: str,
    filename: str,
    *,
    on_progress: Callable[[int, int], Any] | None = None,
) -> int:
    """
    Upload a local file to the printer's storage.

    Arguments:
        session: The shared aiohttp session (from async_get_clientsession).
        base_url: The printer's HTTP base (http://<ip>:8080).
        api_key: The session api key from /login.
        path: The local file path to upload.
        filename: The name to use on the printer (with extension).
        on_progress: Optional callable(bytes_sent, total_bytes) for progress.

    Returns:
        The number of bytes uploaded.

    Raises:
        ElegooPrinterConnectionError: on any failure.

    """
    if not Path(path).is_file():
        msg = f"File not found: {path}"
        raise ElegooPrinterConnectionError(msg)

    md5, size = await asyncio.get_running_loop().run_in_executor(
        None, _md5_and_size_of_file, path
    )
    if size == 0:
        msg = f"Refusing to upload {filename}: the file is empty"
        raise ElegooPrinterConnectionError(msg)

    total_chunks = (size + JUPITER_UPLOAD_CHUNK_SIZE - 1) // JUPITER_UPLOAD_CHUNK_SIZE

    await _upload_start(session, base_url, api_key)

    bytes_sent = 0
    try:
        for chunk_index in range(1, total_chunks + 1):
            offset = (chunk_index - 1) * JUPITER_UPLOAD_CHUNK_SIZE
            chunk = await asyncio.get_running_loop().run_in_executor(
                None, _read_chunk_blocking, path, offset, JUPITER_UPLOAD_CHUNK_SIZE
            )

            form = aiohttp.FormData()
            form.add_field(
                "file_chunk",
                chunk,
                filename=filename,
                content_type="application/octet-stream",
            )

            headers = {
                "file_md5": md5,
                "file_size": str(size),
                "chunk_size": str(len(chunk)),
                "file_name": filename,
                "chunk_index": str(chunk_index),
                "total_chunks": str(total_chunks),
                JUPITER_HEADER_API_KEY: api_key,
                "User-Agent": USER_AGENT,
            }

            url = f"{base_url}{JUPITER_ROUTE_UPLOAD_CHUNK}"
            try:
                async with session.post(
                    url, data=form, headers=headers, timeout=CHUNK_TIMEOUT
                ) as response:
                    body_text = await response.text()
                    if response.status != HTTP_OK:
                        msg = (
                            f"Upload of {filename} failed: HTTP {response.status} "
                            f"at chunk {chunk_index}/{total_chunks}"
                        )
                        raise ElegooPrinterConnectionError(msg)
            except aiohttp.ClientError as err:
                msg = (
                    f"Upload of {filename} failed at chunk "
                    f"{chunk_index}/{total_chunks}: {err!r}"
                )
                raise ElegooPrinterConnectionError(msg) from err

            try:
                body: dict[str, Any] = (
                    json.loads(body_text) if body_text.strip() else {}
                )
            except (ValueError, TypeError):
                body = {}

            bytes_sent += len(chunk)
            if on_progress is not None:
                result = on_progress(bytes_sent, size)
                if inspect.iscoroutine(result):
                    await result

            _LOGGER.debug(
                "Uploaded %d/%d bytes of %s (chunk %d/%d)",
                bytes_sent,
                size,
                filename,
                chunk_index,
                total_chunks,
            )

            if chunk_index == total_chunks and not body.get("Upload complete", False):
                msg = (
                    f"Upload of {filename} ended but the printer did not "
                    f"confirm completion: {body}"
                )
                raise ElegooPrinterConnectionError(msg)  # noqa: TRY301
    except BaseException:
        await _upload_stop(session, base_url, api_key)
        raise

    return bytes_sent
