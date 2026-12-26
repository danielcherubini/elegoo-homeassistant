"""Tests for Jupiter 2 Lovelace card registration."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components import frontend

from custom_components.elegoo_printer import async_remove_entry, async_setup_entry
from custom_components.elegoo_printer.api import ElegooPrinterApiClient
from custom_components.elegoo_printer.const import DOMAIN
from custom_components.elegoo_printer.jupiter2.client import Jupiter2Client
from custom_components.elegoo_printer.jupiter2.const import (
    JUPITER_SNAPSHOT_MODULE,
    JUPITER_UPLOAD_CARD_VERSION,
)
from custom_components.elegoo_printer.jupiter2.ws_bridge import (
    Jupiter2CardRegistration,
    setup_ws_bridge,
)


class _Resources:
    """Minimal Lovelace storage collection double."""

    def __init__(self, items=None, *, loaded=False):
        self.loaded = loaded
        self.items = list(items or [])
        self.load_calls = 0

    async def async_get_info(self):
        self.loaded = True
        self.load_calls += 1
        return {"resources": len(self.items)}

    def async_items(self):
        return self.items

    async def async_create_item(self, data):
        item = {"id": f"resource-{len(self.items) + 1}", **data}
        self.items.append(item)
        return item

    async def async_update_item(self, item_id, updates):
        item = next(item for item in self.items if item["id"] == item_id)
        item.update(updates)
        return item

    async def async_delete_item(self, item_id):
        self.items = [item for item in self.items if item["id"] != item_id]


def _hass(resources=None, *, mode="storage"):
    resources = resources or _Resources()
    return SimpleNamespace(
        data={
            frontend.DATA_EXTRA_MODULE_URL: frontend.UrlManager(MagicMock(), []),
            "lovelace": SimpleNamespace(mode=mode, resources=resources),
        },
        http=SimpleNamespace(async_register_static_paths=AsyncMock()),
    )


async def test_setup_registers_static_path_and_lovelace_resource():
    """Setup must persist the resource before it returns."""
    resources = _Resources()
    hass = _hass(resources)

    await setup_ws_bridge(hass, SimpleNamespace())

    hass.http.async_register_static_paths.assert_awaited_once()
    static_path = hass.http.async_register_static_paths.await_args.args[0][0]
    assert static_path.url_path == "/elegoo"
    assert static_path.path.endswith("/jupiter2/static")
    assert static_path.cache_headers is False
    assert resources.loaded is True
    assert resources.items == [
        {
            "id": "resource-1",
            "res_type": "module",
            "url": (f"/elegoo/jupiter2-upload-card.js?v={JUPITER_UPLOAD_CARD_VERSION}"),
        }
    ]


async def test_registration_updates_old_resource_without_duplicating_it():
    """An existing resource keeps one entry and receives the current version."""
    resources = _Resources(
        [
            {
                "id": "existing",
                "res_type": "module",
                "url": "/elegoo/jupiter2-upload-card.js?v=0.9.0",
            }
        ],
        loaded=True,
    )
    hass = _hass(resources)
    registration = Jupiter2CardRegistration(hass)

    await registration.async_register()
    await registration.async_register()

    assert len(resources.items) == 1
    assert resources.items[0]["url"].endswith(f"?v={JUPITER_UPLOAD_CARD_VERSION}")


async def test_yaml_resources_are_not_modified():
    """YAML-mode users must continue to manage their resource YAML."""
    resources = _Resources(loaded=True)
    hass = _hass(resources, mode="yaml")

    await Jupiter2CardRegistration(hass).async_register()

    hass.http.async_register_static_paths.assert_awaited_once()
    assert resources.items == []


async def test_snapshot_dialog_loads_outside_lovelace_and_unloads():
    """Device pages need the snapshot module even with YAML dashboards."""
    hass = _hass(mode="yaml")
    modules = hass.data[frontend.DATA_EXTRA_MODULE_URL]
    registration = Jupiter2CardRegistration(hass)
    await registration.async_register()
    await registration.async_register()
    assert modules.urls == {JUPITER_SNAPSHOT_MODULE}
    await registration.async_unregister()
    assert not modules.urls


async def test_setup_entry_detects_wrapped_jupiter_client_and_awaits_card_setup():
    """The API factory returns a wrapper; its transport is the Jupiter client."""
    transport = MagicMock(spec=Jupiter2Client)
    api = MagicMock(spec=ElegooPrinterApiClient)
    api.client = transport
    api.offline_setup = True
    api.server = None

    coordinator = MagicMock()
    coordinator.async_start_offline = MagicMock()
    entry = SimpleNamespace(
        entry_id="jupiter-entry",
        domain=DOMAIN,
        title="Jupiter 2",
        data={"transport_type": "jupiter_http"},
        options={},
        runtime_data=None,
        add_update_listener=lambda _listener: lambda: None,
        async_on_unload=lambda action: action,
    )
    hass = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock()

    with (
        patch.object(
            ElegooPrinterApiClient,
            "async_create",
            new=AsyncMock(return_value=api),
        ),
        patch(
            "custom_components.elegoo_printer.ElegooDataUpdateCoordinator",
            return_value=coordinator,
        ),
        patch(
            "custom_components.elegoo_printer.async_get_loaded_integration",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.elegoo_printer.setup_ws_bridge",
            new=AsyncMock(),
        ) as card_setup,
    ):
        assert await async_setup_entry(hass, entry) is True

    card_setup.assert_awaited_once_with(hass, entry)


def test_manifest_loads_card_dependencies_before_entry_setup():
    """Direct dependencies guarantee the HTTP and Lovelace APIs are ready."""
    manifest_path = Path(__file__).parents[2] / "manifest.json"
    manifest = json.loads(manifest_path.read_text())

    assert {"frontend", "http", "lovelace"} <= set(manifest["dependencies"])


async def test_removing_last_jupiter_entry_unregisters_card():
    """Terminal removal cleans up a resource that ordinary reloads preserve."""
    entry = SimpleNamespace(
        entry_id="jupiter-entry",
        data={"transport_type": "jupiter_http"},
        options={},
    )
    hass = MagicMock()
    hass.config_entries.async_entries.return_value = []

    with (
        patch("custom_components.elegoo_printer.camera.forget_pending_video_release"),
        patch(
            "custom_components.elegoo_printer.PrintJobStore.async_remove_entry",
            new=AsyncMock(),
        ),
        patch(
            "custom_components.elegoo_printer.teardown_ws_bridge",
            new=AsyncMock(),
        ) as card_teardown,
    ):
        await async_remove_entry(hass, entry)

    card_teardown.assert_awaited_once_with(hass, entry)


async def test_removing_one_jupiter_entry_keeps_shared_card():
    """Another enabled Jupiter 2 entry still owns the shared resource."""
    entry = SimpleNamespace(
        entry_id="removed-jupiter",
        data={"transport_type": "jupiter_http"},
        options={},
    )
    other_entry = SimpleNamespace(
        entry_id="remaining-jupiter",
        data={"transport_type": "jupiter_http"},
        options={},
    )
    hass = MagicMock()
    hass.config_entries.async_entries.return_value = [other_entry]

    with (
        patch("custom_components.elegoo_printer.camera.forget_pending_video_release"),
        patch(
            "custom_components.elegoo_printer.PrintJobStore.async_remove_entry",
            new=AsyncMock(),
        ),
        patch(
            "custom_components.elegoo_printer.teardown_ws_bridge",
            new=AsyncMock(),
        ) as card_teardown,
    ):
        await async_remove_entry(hass, entry)

    card_teardown.assert_not_awaited()
