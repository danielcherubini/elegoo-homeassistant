"""
Cadence tests for the status-aware poll interval (#470).

Pins the contract that a *reachable but idle* printer is polled on the
per-printer idle interval while anything else keeps the pre-#470 cadence:
2 s on a successful poll of a printer that is busy or that we cannot read,
30 s on a failed poll whatever the option says (that number is #171's retry
cadence, not an #470 knob). Also pins ``_clamp_poll_interval`` directly,
since it is the only thing standing between a hand-edited ``entry.data`` and
a config entry that fails to set up. All doubles come from conftest.
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

from custom_components.elegoo_printer.const import CONF_IDLE_POLL_INTERVAL
from custom_components.elegoo_printer.coordinator import (
    ElegooDataUpdateCoordinator,
    _clamp_poll_interval,
)
from custom_components.elegoo_printer.sdcp.exceptions import (
    ElegooPrinterConnectionError,
)
from custom_components.elegoo_printer.sdcp.models.printer import PrinterData
from custom_components.elegoo_printer.sdcp.models.status import PrinterStatus

if TYPE_CHECKING:
    from types import SimpleNamespace


def _ensure_entry_shim(entry: SimpleNamespace) -> None:
    """Give the SimpleNamespace shim the attrs the HA base class touches."""
    entry.async_on_unload = MagicMock()  # type: ignore[attr-defined]
    entry.pref_disable_polling = False  # type: ignore[attr-defined]


def _make_coordinator(
    hass: MagicMock, entry: SimpleNamespace
) -> ElegooDataUpdateCoordinator:
    """
    Build a coordinator on top of the conftest entry double.

    Mirrors ``tests/test_coordinator.py``: ``config_entry`` reaches the base
    class explicitly (as in production) and the shim supplies the entry
    attributes the base class touches during ``__init__`` and refresh.
    """
    _ensure_entry_shim(entry)
    return ElegooDataUpdateCoordinator(hass, entry=entry)


def _status(current_status: object) -> PrinterData:
    """Wrap a raw ``CurrentStatus`` payload in the shape the poll returns."""
    return PrinterData(status=PrinterStatus({"CurrentStatus": current_status}))


async def test_idle_printer_is_polled_on_the_default_idle_interval(
    hass: MagicMock, entry: SimpleNamespace
) -> None:
    """A reachable idle printer with no option set drops to the 30s default."""
    entry.runtime_data.api.async_get_printer_data.return_value = _status([0])

    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()

    assert coordinator.online is True
    assert coordinator.update_interval == timedelta(seconds=30)


async def test_busy_printer_keeps_the_fast_interval(
    hass: MagicMock, entry: SimpleNamespace
) -> None:
    """A printing printer is still polled every 2s."""
    entry.runtime_data.api.async_get_printer_data.return_value = _status([1])

    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()

    assert coordinator.update_interval == timedelta(seconds=2)


async def test_unknown_status_counts_as_busy(
    hass: MagicMock, entry: SimpleNamespace
) -> None:
    """An unrecognised status code is polled fast, not slow."""
    entry.runtime_data.api.async_get_printer_data.return_value = _status([99])

    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()

    assert coordinator.update_interval == timedelta(seconds=2)


async def test_idle_status_arriving_as_an_int_is_slow(
    hass: MagicMock, entry: SimpleNamespace
) -> None:
    """MQTT sends ``CurrentStatus`` bare, and a bare idle is still idle."""
    entry.runtime_data.api.async_get_printer_data.return_value = _status(0)

    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()

    assert coordinator.update_interval == timedelta(seconds=30)


async def test_configured_idle_interval_is_honoured(
    hass: MagicMock, entry: SimpleNamespace
) -> None:
    """The per-printer option replaces the default for an idle printer."""
    entry.options = {CONF_IDLE_POLL_INTERVAL: 300}
    entry.runtime_data.api.async_get_printer_data.return_value = _status([0])

    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()

    assert coordinator.update_interval == timedelta(seconds=300)


async def test_float_option_from_the_selector_is_honoured(
    hass: MagicMock, entry: SimpleNamespace
) -> None:
    """The number selector stores a float, which must not break the interval."""
    entry.options = {CONF_IDLE_POLL_INTERVAL: 300.0}
    entry.runtime_data.api.async_get_printer_data.return_value = _status([0])

    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()

    assert coordinator.update_interval == timedelta(seconds=300)


async def test_unusable_option_falls_back_instead_of_raising(
    hass: MagicMock, entry: SimpleNamespace
) -> None:
    """A hand-edited value that is not a number yields the default, not an error."""
    entry.options = {CONF_IDLE_POLL_INTERVAL: "soon"}
    entry.runtime_data.api.async_get_printer_data.return_value = _status([0])

    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()

    assert coordinator.update_interval == timedelta(seconds=30)


async def test_option_below_the_minimum_is_clamped_up(
    hass: MagicMock, entry: SimpleNamespace
) -> None:
    """One second is refused; the floor is five."""
    entry.options = {CONF_IDLE_POLL_INTERVAL: 1}
    entry.runtime_data.api.async_get_printer_data.return_value = _status([0])

    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()

    assert coordinator.update_interval == timedelta(seconds=5)


async def test_option_above_the_maximum_is_clamped_down(
    hass: MagicMock, entry: SimpleNamespace
) -> None:
    """A day-long interval is refused; the ceiling is an hour."""
    entry.options = {CONF_IDLE_POLL_INTERVAL: 99999}
    entry.runtime_data.api.async_get_printer_data.return_value = _status([0])

    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()

    assert coordinator.update_interval == timedelta(seconds=3600)


async def test_a_print_starting_flips_the_interval_back_to_fast(
    hass: MagicMock, entry: SimpleNamespace
) -> None:
    """The next poll notices the print and restores the 2s cadence."""
    entry.runtime_data.api.async_get_printer_data.return_value = _status([0])

    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()
    assert coordinator.update_interval == timedelta(seconds=30)

    entry.runtime_data.api.async_get_printer_data.return_value = _status([1])
    await coordinator.async_refresh()

    assert coordinator.update_interval == timedelta(seconds=2)


async def test_failed_poll_keeps_the_offline_interval_whatever_the_option_says(
    hass: MagicMock, entry: SimpleNamespace
) -> None:
    """
    A lost printer stays on the 30s retry cadence (#171).

    The idle option is set to something else on purpose: the idle interval
    governs a printer that answered and said it was idle, and must not be
    traded away for the reconnect cadence of one that did not answer at all.
    """
    entry.options = {CONF_IDLE_POLL_INTERVAL: 600}
    entry.runtime_data.api.async_get_printer_data.side_effect = (
        ElegooPrinterConnectionError("down")
    )

    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()

    assert coordinator.online is False
    assert coordinator.update_interval == timedelta(seconds=30)


def test_clamp_poll_interval_rejects_values_that_are_not_numbers() -> None:
    """Nothing a hand-edited entry can hold reaches ``timedelta`` intact."""
    assert _clamp_poll_interval(None) == 30.0
    assert _clamp_poll_interval("soon") == 30.0
    assert _clamp_poll_interval(float("nan")) == 30.0
    assert _clamp_poll_interval(float("inf")) == 30.0


def test_clamp_poll_interval_clamps_and_passes_usable_values() -> None:
    """
    Anything numeric is squeezed into the selectable range as-is.

    ``True`` is the interesting one: it coerces to ``1.0`` and clamps up to the
    floor, which is a usable answer rather than a crash.
    """
    boolean = True
    assert _clamp_poll_interval(boolean) == 5.0
    assert _clamp_poll_interval(0) == 5.0
    assert _clamp_poll_interval(-1) == 5.0
    assert _clamp_poll_interval(3601) == 3600.0
    assert _clamp_poll_interval(45) == 45.0
    assert _clamp_poll_interval(45.5) == 45.5
