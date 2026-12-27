"""
The "Idle polling interval (seconds)" option in the UI (#470).

The reporter in #470 asks whether the poll interval "can be reduced to a more
reasonable timeframe for idle" -- so the idle interval becomes a per-printer
number on the same Options form that already carries the offline-tolerance box
from #171. Three things make that usable, and each is pinned here:

* the field is offered on *every* transport's options form, because all three
  transports poll at the same idle rate and none of them is likelier than
  another to be the printer the user wants to slow down;
* the form pre-fills the stored value, and 30 s (the rate the integration polls
  at today) for an entry that never set it, so opening the form and saving it
  changes nothing;
* the value survives *every* save path -- including the offline save added for
  #171, which is the path the reporter in #470 is most likely on, since a
  printer that has been polled at 30 s for a year is usually switched off -- and
  including a second save that does not mention the field. That last one is the
  regression this option is most likely to introduce: ``Printer.from_dict`` ->
  ``to_dict`` only emits keys the model owns, so a save path that does not
  re-stamp the value loses it silently the next time the user touches the form.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol
from homeassistant.const import CONF_IP_ADDRESS
from homeassistant.data_entry_flow import FlowResultType

from custom_components.elegoo_printer.config_flow import ElegooOptionsFlowHandler
from custom_components.elegoo_printer.const import (
    CONF_ALLOW_PRINTER_OFFLINE,
    CONF_IDLE_POLL_INTERVAL,
    CONF_PROXY_ENABLED,
    DEFAULT_IDLE_POLL_INTERVAL_SECONDS,
    IDLE_POLL_INTERVAL_MAX_SECONDS,
    IDLE_POLL_INTERVAL_MIN_SECONDS,
)
from custom_components.elegoo_printer.sdcp.exceptions import (
    ElegooConfigFlowConnectionError,
)
from custom_components.elegoo_printer.sdcp.models.printer import Printer

if TYPE_CHECKING:
    from collections.abc import Iterator

_DOC_IP = "192.0.2.10"

WEBSOCKET_ENTRY_DATA = {
    "name": "Centauri Carbon",
    "ip_address": _DOC_IP,
    "transport_type": "websocket",
    "protocol_version": "V3",
    "protocol": "V3",
    "id": "test-board-id",
    "model": "Centauri Carbon",
}

MQTT_ENTRY_DATA = {
    **WEBSOCKET_ENTRY_DATA,
    "name": "Saturn 4",
    "model": "Saturn 4",
    "transport_type": "mqtt",
    "protocol_version": "V1",
    "protocol": "V1.0.0",
}

CC2_ENTRY_DATA = {
    **WEBSOCKET_ENTRY_DATA,
    "name": "Centauri Carbon 2",
    "model": "Centauri Carbon 2",
    "transport_type": "cc2_mqtt",
    "protocol_version": "CC2",
    "protocol": "CC2",
}

# (entry data, options step id) for every transport whose options form must
# carry the field. The ``transport_type``/``protocol_version`` pairs are what
# ``async_step_init`` routes on; the steps are called directly here.
_TRANSPORTS = [
    pytest.param(WEBSOCKET_ENTRY_DATA, "websocket_options", id="websocket"),
    pytest.param(MQTT_ENTRY_DATA, "mqtt_options", id="mqtt"),
    pytest.param(CC2_ENTRY_DATA, "cc2_options", id="cc2"),
]

# A value that is neither the default nor a bound, so a save that wrote the
# default (or a bound) instead of what was typed cannot pass for it.
_TYPED_SECONDS = 300


def _make_options_flow(
    data: dict[str, Any], options: dict[str, Any] | None = None
) -> ElegooOptionsFlowHandler:
    entry = MagicMock()
    entry.data = dict(data)
    entry.options = dict(options or {})
    flow = ElegooOptionsFlowHandler(entry)
    flow.hass = MagicMock()
    # HA >= 2025.12 resolves ``OptionsFlow.config_entry`` through the config-entry
    # registry; the 2025.4 floor short-circuits on the ``_config_entry`` attribute,
    # so this stub is inert there.
    flow.hass.config_entries.async_get_known_entry.return_value = entry
    flow.flow_id = "options-test-flow"
    flow.handler = "elegoo_printer"
    return flow


async def _rendered_form(
    entry_data: dict[str, Any], step: str, options: dict[str, Any] | None = None
) -> vol.Schema:
    """Return the rendered (suggested-values-applied) schema a step shows."""
    flow = _make_options_flow(entry_data, options)
    result = await getattr(flow, f"async_step_{step}")()
    assert result["type"] == FlowResultType.FORM
    return result["data_schema"]


async def _form_fields(flow: ElegooOptionsFlowHandler, step: str) -> set[str]:
    """Names of the fields the given options step renders."""
    result = await getattr(flow, f"async_step_{step}")()
    assert result["type"] == FlowResultType.FORM
    return {str(key) for key in result["data_schema"].schema}


def _field_marker(schema: vol.Schema) -> vol.Marker:
    """Return the schema marker the idle-poll field is registered under."""
    return next(key for key in schema.schema if str(key) == CONF_IDLE_POLL_INTERVAL)


def _field_selector() -> Any:
    """Return the rendered field's own selector, from the WebSocket form."""
    schema = vol.Schema(
        ElegooOptionsFlowHandler._websocket_options_schema(
            is_fdm=True, printer_download=False
        )
    )
    return schema.schema[_field_marker(schema)]


def _suggested_value(schema: vol.Schema) -> Any:
    """Return the value the frontend pre-fills the field with (``suggested_value``)."""
    return (_field_marker(schema).description or {}).get("suggested_value")


def _submission_from_form(schema: vol.Schema, overrides: dict[str, Any]) -> dict:
    """
    Model the submission the Home Assistant frontend makes for a rendered form.

    The browser submits *every* rendered field, each pre-filled with the value
    the form offered it (``suggested_value``, else the field's own default), and
    ``data_entry_flow`` validates that submission through the schema before the
    step ever sees it. Handing a step a partial dict instead would exercise a
    request the UI cannot produce -- which matters most for the second-save test,
    where the pre-filled value is exactly what carries the stored setting
    through the save.
    """
    submission: dict[str, Any] = {}
    for key in schema.schema:
        name = str(key)
        if name in overrides:
            submission[name] = overrides[name]
            continue
        if not isinstance(key, vol.Marker):
            continue
        description = key.description or {}
        if "suggested_value" in description:
            # A stored ``None`` (an optional text field the entry never set)
            # renders as an empty input, which the browser submits as blank --
            # the schema rejects a literal ``None`` for those fields, so the
            # value the UI would send is "nothing for this field".
            if description["suggested_value"] is not None:
                submission[name] = description["suggested_value"]
        elif callable(key.default):
            submission[name] = key.default()
    return schema(submission)


@contextlib.contextmanager
def _printer_state(*, offline: bool) -> Iterator[None]:
    """
    Patch the connection test for a printer that is switched on or off.

    Only the WebSocket step runs a connection test at all -- the MQTT and CC2
    steps save without one -- so this is only entered around a WebSocket save.
    """
    tested = Printer.from_dict({**WEBSOCKET_ENTRY_DATA, "ip_address": _DOC_IP})
    connection = AsyncMock(
        return_value=tested,
        side_effect=(
            ElegooConfigFlowConnectionError("printer is off") if offline else None
        ),
    )
    with patch(
        "custom_components.elegoo_printer.config_flow._async_test_connection",
        new=connection,
    ):
        yield


async def _submit(
    entry_data: dict[str, Any],
    step: str,
    overrides: dict[str, Any],
    *,
    options: dict[str, Any] | None = None,
    offline: bool = False,
) -> dict[str, Any]:
    """
    Render a transport's options form and submit it the way the UI submits it.

    ``overrides`` are what the user typed or toggled; every other rendered field
    goes in with whatever the form pre-filled it with.
    """
    schema = await _rendered_form(entry_data, step, options=options)
    submission = _submission_from_form(schema, overrides)
    flow = _make_options_flow(entry_data, options)
    if step != "websocket_options":
        assert not offline, "only the WebSocket step runs a connection test"
        return await getattr(flow, f"async_step_{step}")(user_input=submission)
    with _printer_state(offline=offline):
        return await flow.async_step_websocket_options(user_input=submission)


def _typed_ip(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build the overrides for a submission that leaves the stored address alone."""
    return {CONF_IP_ADDRESS: _DOC_IP, **(overrides or {})}


class TestFieldIsOfferedOnEveryTransport:
    """All three transports poll at the idle rate, so all three set it."""

    @pytest.mark.parametrize(("entry_data", "step"), _TRANSPORTS)
    async def test_every_options_form_offers_the_field(
        self, entry_data: dict[str, Any], step: str
    ) -> None:
        assert CONF_IDLE_POLL_INTERVAL in await _form_fields(
            _make_options_flow(entry_data), step
        )

    @pytest.mark.parametrize(("entry_data", "step"), _TRANSPORTS)
    async def test_the_field_is_the_last_field_beside_the_offline_box(
        self, entry_data: dict[str, Any], step: str
    ) -> None:
        """One shared helper appends it, so the three forms cannot drift."""
        fields = await _form_fields(_make_options_flow(entry_data), step)
        order = [str(key) for key in (await _rendered_form(entry_data, step)).schema]
        assert fields == set(order)
        assert order[-1] == CONF_IDLE_POLL_INTERVAL
        assert order[-2] == CONF_ALLOW_PRINTER_OFFLINE

    async def test_the_field_is_offered_on_the_resin_options_form_too(
        self,
    ) -> None:
        """
        The WebSocket schema varies by printer type, so pin both halves of it.

        ``_websocket_options_schema`` drops the Canvas and gcode-proxy fields for
        a resin printer. The idle interval is not one of the fields that varies:
        a Saturn that is doing nothing is polled just as uselessly as a Carbon
        that is doing nothing.
        """
        resin = {
            **MQTT_ENTRY_DATA,
            "name": "Saturn 4 Ultra",
            "transport_type": "websocket",
            "protocol_version": "V1",
            "protocol": "V1.0.0",
        }
        assert CONF_IDLE_POLL_INTERVAL in await _form_fields(
            _make_options_flow(resin), "websocket_options"
        )


class TestFieldIsPreFilled:
    """Opening the form and saving it must not change the user's setting."""

    @pytest.mark.parametrize(("entry_data", "step"), _TRANSPORTS)
    async def test_an_entry_that_never_set_it_offers_the_shipped_rate(
        self, entry_data: dict[str, Any], step: str
    ) -> None:
        """
        30 s, the rate the integration polls at today, so nothing changes.

        The field is ``vol.Required`` with a ``default`` -- the same shape
        ``CONF_ALLOW_PRINTER_OFFLINE`` uses -- which is how the frontend fills a
        value the entry never stored. Validating a submission that omits the
        field is what that default is for: it is the value the form itself makes.
        """
        schema = await _rendered_form(entry_data, step)
        submission = _submission_from_form(schema, _typed_ip())
        assert submission[CONF_IDLE_POLL_INTERVAL] == float(
            DEFAULT_IDLE_POLL_INTERVAL_SECONDS
        )

    @pytest.mark.parametrize(("entry_data", "step"), _TRANSPORTS)
    async def test_a_saved_value_is_suggested_back(
        self, entry_data: dict[str, Any], step: str
    ) -> None:
        """The stored value, not the default, is what the form opens on."""
        schema = await _rendered_form(
            entry_data,
            step,
            options={CONF_IDLE_POLL_INTERVAL: 120},
        )
        assert _suggested_value(schema) == 120
        submission = _submission_from_form(schema, _typed_ip())
        assert submission[CONF_IDLE_POLL_INTERVAL] == 120.0


class TestFieldSavesOnEveryTransport:
    """The value has to reach the created entry, on all four save paths."""

    async def test_cc2_options_saves_the_value(self) -> None:
        """The CC2 step saves without any connection test."""
        flow = _make_options_flow(CC2_ENTRY_DATA)
        result = await flow.async_step_cc2_options(
            user_input={
                CONF_IP_ADDRESS: _DOC_IP,
                CONF_IDLE_POLL_INTERVAL: _TYPED_SECONDS,
            }
        )

        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert result["data"][CONF_IDLE_POLL_INTERVAL] == float(_TYPED_SECONDS)

    async def test_mqtt_options_saves_the_value(self) -> None:
        """The MQTT step saves without any connection test either."""
        flow = _make_options_flow(MQTT_ENTRY_DATA)
        result = await flow.async_step_mqtt_options(
            user_input={
                CONF_IP_ADDRESS: _DOC_IP,
                CONF_IDLE_POLL_INTERVAL: _TYPED_SECONDS,
            }
        )

        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert result["data"][CONF_IDLE_POLL_INTERVAL] == float(_TYPED_SECONDS)

    async def test_a_connected_websocket_save_keeps_the_value(self) -> None:
        """The normal WebSocket path, which saves from the *tested* printer."""
        result = await _submit(
            WEBSOCKET_ENTRY_DATA,
            "websocket_options",
            _typed_ip(
                {
                    CONF_PROXY_ENABLED: False,
                    CONF_ALLOW_PRINTER_OFFLINE: False,
                    CONF_IDLE_POLL_INTERVAL: _TYPED_SECONDS,
                }
            ),
        )

        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert result["data"][CONF_IDLE_POLL_INTERVAL] == float(_TYPED_SECONDS)

    async def test_the_offline_websocket_save_keeps_the_value(self) -> None:
        """
        The save the reporter in #470 is most likely to make.

        The printer is switched off, so the connection test raises and the
        options are saved from the *stored* printer (``_offline_options_result``)
        instead of a freshly queried one. ``Printer.from_dict`` -> ``to_dict``
        drops keys the model does not own, so that path has to re-stamp the value
        like the other three -- otherwise the interval set while the printer was
        off is lost on the very save that was written for a printer that is off.
        """
        result = await _submit(
            WEBSOCKET_ENTRY_DATA,
            "websocket_options",
            _typed_ip(
                {
                    CONF_PROXY_ENABLED: False,
                    CONF_ALLOW_PRINTER_OFFLINE: True,
                    CONF_IDLE_POLL_INTERVAL: _TYPED_SECONDS,
                }
            ),
            offline=True,
        )

        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert result["data"][CONF_ALLOW_PRINTER_OFFLINE] is True
        assert result["data"][CONF_IDLE_POLL_INTERVAL] == float(_TYPED_SECONDS)

    @pytest.mark.parametrize(("entry_data", "step"), _TRANSPORTS)
    async def test_saving_the_untouched_form_stores_the_default(
        self, entry_data: dict[str, Any], step: str
    ) -> None:
        """A form submitted exactly as rendered stores 30, not a missing key."""
        result = await _submit(entry_data, step, _typed_ip())

        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert result["data"][CONF_IDLE_POLL_INTERVAL] == float(
            DEFAULT_IDLE_POLL_INTERVAL_SECONDS
        )


class TestTheValueSurvivesASecondSave:
    """
    The regression this option is most likely to introduce.

    ``Printer.from_dict`` -> ``to_dict`` only emits keys the model owns, so the
    stored interval reaches the created entry from ``user_input`` alone. A save
    path that forgets to re-stamp it -- or stamps it from the printer -- drops
    the user's setting the next time they open the form, and drops it silently,
    because every other field survives.
    """

    @pytest.mark.parametrize(("entry_data", "step"), _TRANSPORTS)
    async def test_a_second_save_that_does_not_mention_the_field_keeps_it(
        self, entry_data: dict[str, Any], step: str
    ) -> None:
        """Save 300, re-open the form on the result, and save it again."""
        first = await _submit(
            entry_data, step, _typed_ip({CONF_IDLE_POLL_INTERVAL: _TYPED_SECONDS})
        )
        assert first["type"] == FlowResultType.CREATE_ENTRY
        assert first["data"][CONF_IDLE_POLL_INTERVAL] == float(_TYPED_SECONDS)

        # The data of the created entry is what the next options flow is handed.
        schema = await _rendered_form(first["data"], step)
        assert _suggested_value(schema) == float(_TYPED_SECONDS)

        second = await _submit(first["data"], step, _typed_ip())

        assert second["type"] == FlowResultType.CREATE_ENTRY
        assert second["data"][CONF_IDLE_POLL_INTERVAL] == float(_TYPED_SECONDS)

    async def test_a_second_offline_save_keeps_it_too(self) -> None:
        """The same on the offline path: both saves happen with the printer off."""
        first = await _submit(
            WEBSOCKET_ENTRY_DATA,
            "websocket_options",
            _typed_ip(
                {
                    CONF_PROXY_ENABLED: False,
                    CONF_ALLOW_PRINTER_OFFLINE: True,
                    CONF_IDLE_POLL_INTERVAL: _TYPED_SECONDS,
                }
            ),
            offline=True,
        )
        assert first["data"][CONF_IDLE_POLL_INTERVAL] == float(_TYPED_SECONDS)

        second = await _submit(
            first["data"],
            "websocket_options",
            _typed_ip({CONF_PROXY_ENABLED: False}),
            offline=True,
        )

        assert second["type"] == FlowResultType.CREATE_ENTRY
        assert second["data"][CONF_IDLE_POLL_INTERVAL] == float(_TYPED_SECONDS)


class TestTheSelectorBoundsTheValue:
    """5 s to 1 h, entered as a number rather than dragged along a slider."""

    @pytest.mark.parametrize("too_small", [1, 0, -30])
    def test_a_value_below_the_minimum_is_refused(self, too_small: float) -> None:
        with pytest.raises(vol.Invalid):
            _field_selector()(too_small)

    def test_a_value_above_the_maximum_is_refused(self) -> None:
        with pytest.raises(vol.Invalid):
            _field_selector()(IDLE_POLL_INTERVAL_MAX_SECONDS + 1)

    @pytest.mark.parametrize(
        "allowed",
        [
            IDLE_POLL_INTERVAL_MIN_SECONDS,
            DEFAULT_IDLE_POLL_INTERVAL_SECONDS,
            IDLE_POLL_INTERVAL_MAX_SECONDS,
        ],
    )
    def test_the_bounds_themselves_are_accepted(self, allowed: float) -> None:
        assert _field_selector()(allowed) == float(allowed)

    def test_the_field_is_a_box_with_a_seconds_unit(self) -> None:
        """
        A 5-to-3600 range is unusable as a slider, so the mode is pinned.

        ``NumberSelectorConfig`` defaults ``mode`` to SLIDER, so ``BOX`` is a
        decision and not an accident of omission; the seconds unit is what makes
        the bare number readable in the form.
        """
        config = _field_selector().config
        assert config["mode"] == "box"
        assert config["unit_of_measurement"] == "s"
        assert config["min"] == float(IDLE_POLL_INTERVAL_MIN_SECONDS)
        assert config["max"] == float(IDLE_POLL_INTERVAL_MAX_SECONDS)
