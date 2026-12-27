"""Jupiter 2 upload service tests with HA's temporary file handling."""

from __future__ import annotations

import asyncio
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import voluptuous as vol
from homeassistant.components.file_upload import FileUploadData
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context
from homeassistant.core_config import Config
from homeassistant.exceptions import ServiceValidationError, Unauthorized, UnknownUser

from custom_components import elegoo_printer as integration
from custom_components.elegoo_printer.jupiter2 import upload
from custom_components.elegoo_printer.jupiter2.client import Jupiter2Client
from custom_components.elegoo_printer.sdcp.exceptions import (
    ElegooPrinterConnectionError,
)


@pytest.fixture
def printer(tmp_path, monkeypatch):
    """Set up a loaded entry and mock the printer's HTTP responses."""
    client = Jupiter2Client("192.0.2.1")
    client.api_key = "test-key"
    client.print_start = AsyncMock()
    hass = MagicMock()
    hass.config = Config(hass, str(tmp_path))
    hass.config.allowlist_external_dirs = set()
    hass.auth.async_get_user = AsyncMock(return_value=SimpleNamespace(is_admin=False))
    hass.async_add_executor_job = asyncio.to_thread
    hass.config_entries.async_get_entry.return_value = SimpleNamespace(
        domain=integration.DOMAIN,
        state=ConfigEntryState.LOADED,
        runtime_data=SimpleNamespace(api=SimpleNamespace(client=client)),
    )
    files = FileUploadData(tmp_path, {})
    hass.data = {"file_upload": files}
    session = MagicMock()
    response = session.post.return_value.__aenter__.return_value
    response.status = 200
    response.text = AsyncMock(return_value='{"Upload complete": true}')
    monkeypatch.setattr(integration, "async_get_clientsession", lambda hass: session)

    def stage(file_id, data, name="Moon%202.goo"):
        files.files[file_id] = name
        files.file_dir(file_id).mkdir()
        files.file_path(file_id).write_bytes(data)

    async def send(*, user_id=None, **kwargs):
        data = integration.SERVICE_JUPITER2_UPLOAD_SCHEMA({"entry_id": "j2", **kwargs})
        return await integration._async_jupiter2_upload(
            hass, SimpleNamespace(data=data, context=Context(user_id=user_id))
        )

    def assert_clean():
        assert files.files == {}
        assert list(tmp_path.iterdir()) == []

    return SimpleNamespace(
        client=client,
        hass=hass,
        session=session,
        response=response,
        stage=stage,
        send=send,
        assert_clean=assert_clean,
    )


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"file": "id", "file_path": "/config/model.goo"},
        {"file": []},
        {"file": ["a", "a"]},
        {"file": ["a", ""]},
    ],
)
def test_one_source_required(data):
    """Reject empty, ambiguous or duplicate sources."""
    with pytest.raises(vol.Invalid):
        integration.SERVICE_JUPITER2_UPLOAD_SCHEMA({"entry_id": "j2", **data})


async def test_upload_selector_file(printer):
    """A file from the native selector defaults to upload only."""
    printer.stage("one", b"moon")
    result = await printer.send(file="one")
    assert result["success"]
    assert result["filename"] == "Moon 2.goo"
    printer.client.print_start.assert_not_awaited()
    printer.assert_clean()


async def test_upload_parts_in_order(printer, monkeypatch):
    """HA parts form one checksummed file, including across printer chunk boundaries."""
    monkeypatch.setattr(upload, "JUPITER_UPLOAD_CHUNK_SIZE", 5)
    form = MagicMock()
    monkeypatch.setattr(upload.aiohttp, "FormData", form)
    printer.stage("second", b"defghijk")
    printer.stage("first", b"abc")
    result = await printer.send(
        file=["first", "second"], filename="New.goo", file_size=11, start=True
    )
    assert result["success"]
    parts = [call.args[1] for call in form.return_value.add_field.call_args_list]
    assert parts == [b"abcde", b"fghij", b"k"]
    digest = hashlib.md5(b"abcdefghijk", usedforsecurity=False).hexdigest()
    requests = printer.session.post.call_args_list
    assert len(requests) == 4
    for index, request in enumerate(requests[1:], start=1):
        headers = request.kwargs["headers"]
        assert headers["file_md5"] == digest
        assert headers["file_name"] == "New.goo"
        assert headers["file_size"] == "11"
        assert headers["chunk_index"] == str(index)
        assert headers["total_chunks"] == "3"
    printer.client.print_start.assert_awaited_once_with("New.goo")
    printer.assert_clean()


@pytest.mark.parametrize(
    "options",
    [
        {"file_size": 20},
        {"filename": "../model.goo"},
        {"filename": "bad\nname.goo"},
        {"file": ["first", "missing", "second"]},
    ],
)
async def test_invalid_upload_releases_all_parts(printer, options):
    """Even parts after a missing ID are removed."""
    printer.stage("first", b"abc")
    printer.stage("second", b"def")
    result = await printer.send(**({"file": ["first", "second"]} | options))
    assert not result["success"]
    printer.session.post.assert_not_called()
    printer.assert_clean()


async def test_unknown_entry_releases_file(printer):
    """An invalid dashboard entry must not leave a file on HA."""
    printer.stage("one", b"moon")
    printer.hass.config_entries.async_get_entry.return_value = None
    result = await printer.send(file="one")
    assert not result["success"]
    printer.session.post.assert_not_called()
    printer.assert_clean()


async def test_rejected_upload_releases_parts(printer):
    """A failed upload cannot start a print."""
    printer.stage("one", b"aa")
    printer.stage("two", b"bb")
    printer.response.text.return_value = "{}"
    result = await printer.send(file=["one", "two"], start=True)
    assert not result["success"]
    assert "did not confirm" in result["error"]
    printer.client.print_start.assert_not_awaited()
    printer.assert_clean()


async def test_cancel_releases_parts(printer):
    """A cancelled transfer still releases HA files and the printer lock."""
    printer.stage("one", b"moon")
    printer.response.text.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await printer.send(file="one")
    assert not printer.client.upload_lock.locked()
    printer.assert_clean()


async def test_login_refusal_releases_staged_upload(printer):
    """A competing binding rejects the upload before transfer and releases files."""
    printer.stage("one", b"moon")
    printer.client.api_key = None
    printer.client._is_connected = True
    printer.client._http = MagicMock()
    response = MagicMock()
    response.json.return_value = {"code": 400, "msg": "IP already bound"}
    printer.client._http.request = AsyncMock(return_value=response)
    result = await printer.send(file="one")
    assert not result["success"]
    assert "IP already bound" in result["error"]
    assert printer.client.is_connected
    printer.session.post.assert_not_called()
    printer.client.print_start.assert_not_awaited()
    assert not printer.client.upload_lock.locked()
    printer.assert_clean()


async def test_start_failure_releases_file(printer):
    """A refusal to start is distinct from an upload failure."""
    printer.stage("one", b"moon")
    printer.client.print_start.side_effect = ElegooPrinterConnectionError("busy")
    result = await printer.send(file="one", start=True)
    assert not result["success"]
    assert "Uploaded Moon 2.goo, but starting failed" in result["error"]
    printer.assert_clean()


@pytest.mark.parametrize("user_id", [None, "admin"])
async def test_allowed_host_upload_keeps_original_file(printer, tmp_path, user_id):
    """Admins and internal automations keep the original allowed file."""
    path = tmp_path / "model.ctb"
    path.write_bytes(b"keep me")
    printer.hass.config.allowlist_external_dirs = {str(tmp_path)}
    printer.hass.auth.async_get_user.return_value = SimpleNamespace(is_admin=True)
    result = await printer.send(file_path=str(path), user_id=user_id)
    assert result["success"]
    assert result["filename"] == path.name
    assert path.read_bytes() == b"keep me"


@pytest.mark.parametrize("known_user", [False, True])
async def test_host_upload_requires_admin_before_file_access(printer, known_user):
    """User-controlled paths never reach filesystem checks for unauthorized callers."""
    printer.hass.auth.async_get_user.return_value = (
        SimpleNamespace(is_admin=False) if known_user else None
    )
    printer.hass.async_add_executor_job = AsyncMock()
    error = Unauthorized if known_user else UnknownUser
    with pytest.raises(error):
        await printer.send(
            user_id="ordinary-user",
            file_path="/config/secrets.yaml",
            filename="print.goo",
        )
    printer.hass.async_add_executor_job.assert_not_awaited()
    printer.session.post.assert_not_called()


@pytest.mark.parametrize("user_id", [None, "admin"])
@pytest.mark.parametrize(
    "source_kind",
    ["outside", "traversal", "symlink", "relative", "directory", "missing"],
)
async def test_host_path_restrictions(
    printer, tmp_path, monkeypatch, source_kind, user_id
):
    """Even trusted callers cannot upload paths outside the resolved allowlist."""
    allowed = tmp_path / "prints"
    allowed.mkdir()
    secret = tmp_path / "secrets.yaml"
    secret.write_text("test-only synthetic secret")
    link = allowed / "print.goo"
    link.symlink_to(secret)
    paths = {
        "outside": secret,
        "traversal": allowed / ".." / secret.name,
        "symlink": link,
        "relative": "prints/model.goo",
        "directory": allowed,
        "missing": allowed / "missing.goo",
    }
    printer.hass.config.allowlist_external_dirs = {str(allowed)}
    printer.hass.auth.async_get_user.return_value = SimpleNamespace(is_admin=True)
    upload_file = AsyncMock()
    monkeypatch.setattr(integration, "jupiter2_upload_file", upload_file)
    with pytest.raises(ServiceValidationError):
        await printer.send(
            file_path=str(paths[source_kind]), filename="print.goo", user_id=user_id
        )
    upload_file.assert_not_awaited()
    printer.session.post.assert_not_called()
    assert secret.read_text() == "test-only synthetic secret"


async def test_host_upload_denied_without_allowed_directories(printer, tmp_path):
    """Admin status alone does not allow reading host files."""
    path = tmp_path / "model.goo"
    path.write_bytes(b"test-only")
    printer.hass.auth.async_get_user.return_value = SimpleNamespace(is_admin=True)
    with pytest.raises(ServiceValidationError, match="directory is not allowed"):
        await printer.send(file_path=str(path), user_id="admin")
    printer.session.post.assert_not_called()


async def test_browser_upload_remains_available_to_non_admin(printer):
    """Browser upload IDs do not require host filesystem privileges."""
    printer.stage("one", b"moon")
    result = await printer.send(file="one", user_id="ordinary-user")
    assert result["success"]
    printer.hass.auth.async_get_user.assert_not_awaited()
    printer.assert_clean()


async def test_upload_id_cannot_be_used_as_a_host_path(printer, tmp_path):
    """An existing filename is not a valid frontend upload ID."""
    path = tmp_path / "secrets.yaml"
    path.write_bytes(b"test-only")
    result = await printer.send(
        file=str(path), filename="print.goo", user_id="ordinary"
    )
    assert not result["success"]
    printer.session.post.assert_not_called()
    assert path.read_bytes() == b"test-only"
