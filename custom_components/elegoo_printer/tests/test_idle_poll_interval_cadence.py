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

from custom_components.elegoo_printer.cc2.models import CC2StatusMapper
from custom_components.elegoo_printer.const import CONF_IDLE_POLL_INTERVAL
from custom_components.elegoo_printer.coordinator import (
    ElegooDataUpdateCoordinator,
    _clamp_poll_interval,
)
from custom_components.elegoo_printer.sdcp.exceptions import (
    ElegooPrinterConnectionError,
)
from custom_components.elegoo_printer.sdcp.models.enums import PrinterType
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


async def test_an_unrecognised_sdcp_status_counts_as_busy(
    hass: MagicMock, entry: SimpleNamespace
) -> None:
    """
    An unrecognised ``CurrentStatus`` code is polled fast, not slow.

    The path this pins is SDCP's: ``CurrentStatus: [99]`` goes through
    ``PrinterStatus.from_list``, which returns ``None`` for a code it does not
    know, and an unreadable status is busy. CC2 is the opposite and is pinned
    separately by
    ``test_an_unrecognised_cc2_status_is_polled_on_the_idle_interval`` --
    ``CC2StatusMapper`` resolves an unknown code to ``IDLE`` before the
    coordinator ever sees it.
    """
    entry.runtime_data.api.async_get_printer_data.return_value = _status([99])

    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()

    assert coordinator.update_interval == timedelta(seconds=2)


async def test_an_unrecognised_cc2_status_is_polled_on_the_idle_interval(
    hass: MagicMock, entry: SimpleNamespace
) -> None:
    """
    A CC2 status code the mapper does not know is polled at the *idle* rate.

    This is a known hole, pinned on purpose. ``CC2StatusMapper.MACHINE_STATUS_MAP``
    looks the code up with ``.get(code, ElegooMachineStatus.IDLE)``, so a CC2 on
    newer firmware -- one that reports a status code this integration has never
    heard of -- arrives at the coordinator already resolved to ``IDLE``, and
    ``_printer_is_busy`` therefore calls it idle. That is the opposite of the SDCP
    path above, where the same unknown code yields ``None`` and is treated as busy.

    The test is built through the real mapper so that it breaks if the mapper is
    ever fixed to report an unknown code as unknown: a future change to
    ``MACHINE_STATUS_MAP`` should flip this assertion deliberately, not silently
    change a printer's poll cadence. Changing the mapper itself is out of scope
    for #470.
    """
    entry.options = {CONF_IDLE_POLL_INTERVAL: 300}
    entry.runtime_data.api.async_get_printer_data.return_value = PrinterData(
        status=CC2StatusMapper.map_status(
            {"machine_status": {"status": 999}}, PrinterType.FDM
        )
    )

    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()

    assert coordinator.update_interval == timedelta(seconds=300)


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


async def test_an_oserror_poll_keeps_the_offline_interval_whatever_the_option_says(
    hass: MagicMock, entry: SimpleNamespace
) -> None:
    """
    A bare ``OSError`` also stays on the 30s retry cadence (#171).

    Pins #171's retry cadence against the idle option the same way
    ``test_failed_poll_keeps_the_offline_interval_whatever_the_option_says``
    pins it against a transport error. The two failure branches are separate, so
    a printer that starts raising something outside ``PRINT_TRANSPORT_ERRORS``
    (a bare ``OSError``, a ``ConnectionResetError``) must not inherit the idle
    interval left behind by the last successful poll -- with the option at an
    hour that would mean retrying a printer once an hour.
    """
    entry.options = {CONF_IDLE_POLL_INTERVAL: 3600}
    entry.runtime_data.api.async_get_printer_data.side_effect = OSError(
        101, "Network is unreachable"
    )

    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()

    assert coordinator.online is False
    assert coordinator.update_interval == timedelta(seconds=30)


async def test_an_unexpected_error_poll_drops_to_the_retry_cadence(
    hass: MagicMock, entry: SimpleNamespace
) -> None:
    """
    An error outside the two named families still counts as a failed poll (#470).

    The two written branches cover transport errors and ``OSError``. Anything
    else -- a parse error on a malformed frame, a ``KeyError`` on a payload whose
    shape changed -- escapes to Home Assistant's own catch-all, which marks the
    refresh failed but touches neither ``online`` nor ``update_interval``. Before
    #470 the interval a successful poll left behind was always 2s, so that was
    cheap; now an idle poll can leave an hour, and a half-broken printer would be
    retried once an hour while still being called online.
    """
    entry.options = {CONF_IDLE_POLL_INTERVAL: 3600}
    entry.runtime_data.api.async_get_printer_data.return_value = _status([0])

    coordinator = _make_coordinator(hass, entry)
    await coordinator.async_refresh()
    # The precondition this test exists for: a successful idle poll really did
    # leave the coordinator waiting an hour.
    assert coordinator.update_interval == timedelta(seconds=3600)

    entry.runtime_data.api.async_get_printer_data.side_effect = RuntimeError("boom")
    # ``async_refresh`` folds the re-raised exception into
    # ``last_update_success``, so there is nothing to catch here.
    await coordinator.async_refresh()

    assert coordinator.update_interval == timedelta(seconds=30)
    assert coordinator.online is False
    assert coordinator.last_update_success is False
    # The branch must re-raise the original, not wrap it: HA's ``except
    # UpdateFailed`` path logs no traceback and would swallow the diagnostic
    # this branch exists to keep.
    assert isinstance(coordinator.last_exception, RuntimeError)


def test_clamp_poll_interval_rejects_values_that_are_not_numbers() -> None:
    """
    Nothing a hand-edited entry can hold reaches ``timedelta`` intact.

    ``10**400`` is the shape JSON can hold that is *a number* and still
    unusable: ``json.loads`` hands back an ``int``, and ``float()`` of an int
    that large raises ``OverflowError`` rather than returning ``inf``.
    """
    assert _clamp_poll_interval(None) == 30.0
    assert _clamp_poll_interval("soon") == 30.0
    assert _clamp_poll_interval(float("nan")) == 30.0
    assert _clamp_poll_interval(float("inf")) == 30.0
    assert _clamp_poll_interval(10**400) == 30.0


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
    # The clamped value is the bound, which is an `int` on its own; the return
    # is wrapped so it matches the `-> float` annotation.
    assert type(_clamp_poll_interval(3601)) is float
    assert _clamp_poll_interval(45) == 45.0
    assert _clamp_poll_interval(45.5) == 45.5
