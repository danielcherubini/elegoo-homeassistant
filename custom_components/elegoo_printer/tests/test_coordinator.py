"""
Characterization tests for the ElegooDataUpdateCoordinator (mock-only).

Pins the refresh contract: happy path data/online/interval, the
connection-failure path (reconnect + UpdateFailed), has_canvas gating, the
CC2 early-return guard, and the 2s/30s interval flip on each
success/failure. All doubles come from the conftest fixtures.
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

from homeassistant.helpers.update_coordinator import UpdateFailed

if TYPE_CHECKING:
    from types import SimpleNamespace

from custom_components.elegoo_printer.cc2.client import ElegooCC2Client
from custom_components.elegoo_printer.const import CONF_HAS_CANVAS
from custom_components.elegoo_printer.coordinator import ElegooDataUpdateCoordinator
from custom_components.elegoo_printer.sdcp.exceptions import (
    ElegooPrinterConnectionError,
)
from custom_components.elegoo_printer.sdcp.models.enums import TransportType
from custom_components.elegoo_printer.sdcp.models.printer import Printer, PrinterData
from custom_components.elegoo_printer.sdcp.models.status import PrinterStatus


def _ensure_entry_shim(entry: SimpleNamespace) -> None:
    """Give the SimpleNamespace shim the attrs the HA base class touches."""
    entry.async_on_unload = MagicMock()  # type: ignore[attr-defined]
    entry.pref_disable_polling = False  # type: ignore[attr-defined]


def _make_coordinator(
    hass: MagicMock, entry: SimpleNamespace
) -> ElegooDataUpdateCoordinator:
    """
    Build a coordinator on top of the conftest entry double.

    ``config_entry`` is passed explicitly to the base class (as in production),
    so no ``current_entry`` contextvar needs to be set first. The shim supplies
    the entry attributes the base class touches during ``__init__`` and refresh.
    """
    _ensure_entry_shim(entry)
    return ElegooDataUpdateCoordinator(hass, entry=entry)


async def test_refresh_happy_path_updates_data_and_interval(
    hass: MagicMock, entry: SimpleNamespace
) -> None:
    """A successful poll sets data, online=True, and the 2s interval."""
    printer_data = PrinterData()
    entry.runtime_data.api.async_get_printer_data.return_value = printer_data
    # The first refresh also performs a firmware check (rate-limited).
    entry.runtime_data.api.async_get_firmware_update_info.return_value = None

    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()

    assert coordinator.data is printer_data
    assert coordinator.online is True
    assert coordinator.last_update_success is True
    assert coordinator.update_interval == timedelta(seconds=2)
    # The firmware check ran exactly once on the first refresh.
    entry.runtime_data.api.async_get_firmware_update_info.assert_awaited_once()


async def test_refresh_connection_failure_reports_offline_and_slow_interval(
    hass: MagicMock,
    entry: SimpleNamespace,
) -> None:
    """A connection error invokes api.reconnect() and records UpdateFailed."""
    entry.runtime_data.api.async_get_printer_data.side_effect = (
        ElegooPrinterConnectionError("down")
    )
    # api.reconnect may raise ConnectionError; the coordinator must swallow it.
    entry.runtime_data.api.reconnect.side_effect = ConnectionError("reconnect failed")

    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()

    assert coordinator.online is False
    assert coordinator.last_update_success is False
    assert isinstance(coordinator.last_exception, UpdateFailed)
    assert coordinator.update_interval == timedelta(seconds=30)
    # The transient reconnect error is eaten (not propagated).
    entry.runtime_data.api.reconnect.assert_awaited_once()


async def test_refresh_succeeds_again_flips_interval_back_to_2s(
    hass: MagicMock,
    entry: SimpleNamespace,
) -> None:
    """After a failure, the next success restores the 2s interval."""
    entry.runtime_data.api.async_get_printer_data.side_effect = (
        ElegooPrinterConnectionError("down")
    )
    entry.runtime_data.api.reconnect.side_effect = ConnectionError("reconnect failed")

    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()
    assert coordinator.online is False
    assert coordinator.update_interval == timedelta(seconds=30)

    printer_data = PrinterData()
    entry.runtime_data.api.async_get_printer_data.side_effect = None
    entry.runtime_data.api.async_get_printer_data.return_value = printer_data
    await coordinator.async_refresh()

    assert coordinator.data is printer_data
    assert coordinator.online is True
    assert coordinator.update_interval == timedelta(seconds=2)


async def test_one_failed_poll_is_retried_before_going_offline(
    hass: MagicMock,
    entry: SimpleNamespace,
) -> None:
    """A single missed answer keeps an online printer available."""
    api = entry.runtime_data.api
    api.async_get_firmware_update_info.return_value = None
    api.async_get_printer_data.return_value = PrinterData()
    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()

    recovered = PrinterData()
    api.async_get_printer_data.side_effect = [
        ElegooPrinterConnectionError("slow answer"),
        recovered,
    ]
    api.reconnect.return_value = True
    await coordinator.async_refresh()

    assert coordinator.data is recovered
    assert coordinator.online is True
    assert coordinator.last_update_success is True
    assert coordinator.update_interval == timedelta(seconds=2)
    api.reconnect.assert_awaited_once()


async def test_second_failed_poll_goes_offline_without_more_attempts(
    hass: MagicMock,
    entry: SimpleNamespace,
) -> None:
    """A real outage is reported after two polls and one reconnect."""
    api = entry.runtime_data.api
    api.async_get_firmware_update_info.return_value = None
    api.async_get_printer_data.return_value = PrinterData()
    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()

    api.async_get_printer_data.reset_mock()
    api.async_get_printer_data.side_effect = ElegooPrinterConnectionError("down")
    api.reconnect.return_value = True
    await coordinator.async_refresh()

    assert coordinator.online is False
    assert isinstance(coordinator.last_exception, UpdateFailed)
    assert coordinator.update_interval == timedelta(seconds=30)
    assert api.async_get_printer_data.await_count == 2
    api.reconnect.assert_awaited_once()

    # Already offline: the 30 s cadence polls once per interval.
    await coordinator.async_refresh()
    assert api.async_get_printer_data.await_count == 3


async def test_has_canvas_rate_limits_canvas_check_even_on_failure(
    hass: MagicMock,
    entry: SimpleNamespace,
) -> None:
    """With has_canvas, a failed canvas check still updates the rate-limit."""
    entry.data[CONF_HAS_CANVAS] = True
    entry.options = {CONF_HAS_CANVAS: True}
    entry.runtime_data.api.async_get_printer_data.return_value = PrinterData()
    entry.runtime_data.api.async_get_canvas_status.side_effect = (
        ElegooPrinterConnectionError("canvas down")
    )

    coordinator = _make_coordinator(hass, entry)
    assert coordinator._has_canvas is True

    await coordinator.async_refresh()

    assert coordinator.online is True
    entry.runtime_data.api.async_get_canvas_status.assert_awaited_once()
    # Rate-limited even on failure.
    assert coordinator._last_canvas_check is not None


async def test_cc2_transition_replay_skips_non_cc2_clients(
    hass: MagicMock,
    entry: SimpleNamespace,
) -> None:
    """
    The CC2 transition-replay guard is a no-op for mock (non-CC2) clients.

    The guard is an early return on ``api.printer.transport_type !=
    TransportType.CC2_MQTT``; a plain MagicMock's ``transport_type`` is
    never the CC2 enum, so replay bails out before the client is touched.
    """
    api = entry.runtime_data.api
    assert not isinstance(api.client, ElegooCC2Client)

    coordinator = _make_coordinator(hass, entry)
    coordinator._replay_cc2_print_status_transitions()

    # The guard early-returned: no attribute access happened on the mock.
    api.client.assert_not_called()


async def test_cc2_transition_replay_consumes_queue_for_cc2_clients(
    hass: MagicMock,
    entry: SimpleNamespace,
) -> None:
    """
    A CC2 client passes the guard, so the transition queue is replayed.

    Pins the guard direction (``transport_type != CC2_MQTT``): a CC2
    transport must go through the replay, not the early return — a
    ``==``/``!=`` flip breaks this test.
    """
    api = entry.runtime_data.api
    api.printer.transport_type = TransportType.CC2_MQTT
    snapshot = PrinterStatus()
    api.client.consume_print_status_transition_queue.return_value = [snapshot]

    coordinator = _make_coordinator(hass, entry)
    set_updated_data = MagicMock()
    coordinator.async_set_updated_data = set_updated_data  # type: ignore[invalid-assignment]
    original_status = api.printer_data.status

    coordinator._replay_cc2_print_status_transitions()

    # The guard passed: the client's queue was consumed.
    api.client.consume_print_status_transition_queue.assert_called_once()
    # The queued snapshot was replayed.
    set_updated_data.assert_called_once_with(api.printer_data)
    # The live status is restored after the replay.
    assert api.printer_data.status is original_status


async def test_firmware_check_is_rate_limited_across_refreshes(
    hass: MagicMock,
    entry: SimpleNamespace,
) -> None:
    """The firmware check only runs again after the 12h interval."""
    entry.runtime_data.api.async_get_printer_data.return_value = PrinterData()
    entry.runtime_data.api.async_get_firmware_update_info.return_value = None

    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()
    entry.runtime_data.api.async_get_firmware_update_info.assert_awaited_once()

    # Follow-up refresh within the 12h window skips the firmware endpoint.
    await coordinator.async_refresh()
    entry.runtime_data.api.async_get_firmware_update_info.assert_awaited_once()


async def test_failed_firmware_check_keeps_the_last_result(
    hass: MagicMock,
    entry: SimpleNamespace,
) -> None:
    """An empty result from a failed check leaves the known update in place."""
    printer_data = PrinterData()
    entry.runtime_data.api.async_get_printer_data.return_value = printer_data
    known = {"update_available": True, "current_version": "V1.1.40"}
    entry.runtime_data.api.async_get_firmware_update_info.return_value = known

    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()
    assert coordinator.data.firmware_update_info == known

    # Next due check fails: the API returns {}.
    entry.runtime_data.api.async_get_firmware_update_info.return_value = {}
    coordinator._last_firmware_check = None
    await coordinator.async_refresh()

    assert coordinator.data.firmware_update_info == known


async def test_refresh_fetches_the_file_list_for_cc2_once_per_interval(
    hass: MagicMock, entry: SimpleNamespace
) -> None:
    """A CC2 client gets its file list on the first poll, then every ten minutes."""
    entry.runtime_data.api.async_get_printer_data.return_value = PrinterData()
    entry.runtime_data.api.async_get_firmware_update_info.return_value = None
    entry.runtime_data.api.client = ElegooCC2Client(
        "192.168.1.1", "TESTSN", printer=Printer()
    )
    entry.runtime_data.api.async_get_file_list = AsyncMock(return_value={})

    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()
    await coordinator.async_refresh()

    entry.runtime_data.api.async_get_file_list.assert_awaited_once()
    assert coordinator.online is True


async def test_refresh_does_not_fetch_a_file_list_for_other_clients(
    hass: MagicMock, entry: SimpleNamespace
) -> None:
    """Only the CC2 client has a file list; a mock client must not be asked."""
    entry.runtime_data.api.async_get_printer_data.return_value = PrinterData()
    entry.runtime_data.api.async_get_firmware_update_info.return_value = None
    entry.runtime_data.api.async_get_file_list = AsyncMock(return_value={})

    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()

    entry.runtime_data.api.async_get_file_list.assert_not_awaited()
    assert coordinator.online is True
