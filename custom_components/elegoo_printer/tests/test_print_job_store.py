"""The saved print job of a printer, kept across restarts."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.elegoo_printer.gcode.store import PrintJobStore

STATE = {"job": {"task_id": "task-1", "filename": "part.gcode"}, "payload": None}


def _store() -> tuple[PrintJobStore, MagicMock]:
    with patch("custom_components.elegoo_printer.gcode.store.Store") as store_cls:
        store = PrintJobStore(MagicMock(), "entry-1")
    return store, store_cls.return_value


def test_an_unchanged_state_is_not_saved_again() -> None:
    store, backing = _store()

    store.save(STATE)
    store.save(dict(STATE))

    assert backing.async_delay_save.call_count == 1
    data_func = backing.async_delay_save.call_args.args[0]
    assert data_func() == STATE


def test_a_loaded_state_is_not_saved_back() -> None:
    store, backing = _store()
    backing.async_load = AsyncMock(return_value=STATE)

    assert asyncio.run(store.async_load()) == STATE
    store.save(dict(STATE))

    backing.async_delay_save.assert_not_called()


def test_something_other_than_a_saved_job_loads_as_nothing() -> None:
    store, backing = _store()
    backing.async_load = AsyncMock(return_value=["not", "a", "job"])

    assert asyncio.run(store.async_load()) is None


def test_every_setup_of_an_entry_shares_its_store() -> None:
    """A reload reads back a save still waiting to be written."""
    hass = MagicMock()
    hass.data = {}
    with patch("custom_components.elegoo_printer.gcode.store.Store"):
        first = PrintJobStore.for_entry(hass, "entry-1")
        again = PrintJobStore.for_entry(hass, "entry-1")
        other = PrintJobStore.for_entry(hass, "entry-2")

    assert first is again
    assert first is not other


def test_removing_an_entry_deletes_its_saved_job() -> None:
    hass = MagicMock()
    hass.data = {}
    with patch("custom_components.elegoo_printer.gcode.store.Store") as store_cls:
        store_cls.return_value.async_remove = AsyncMock()
        PrintJobStore.for_entry(hass, "entry-1")
        asyncio.run(PrintJobStore.async_remove_entry(hass, "entry-1"))

    store_cls.return_value.async_remove.assert_awaited_once()
    assert "entry-1" not in next(iter(hass.data.values()))
