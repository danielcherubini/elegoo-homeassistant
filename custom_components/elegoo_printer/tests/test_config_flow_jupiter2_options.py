"""Regression coverage for Jupiter 2 options form submission."""

from unittest.mock import MagicMock

import pytest
from homeassistant.const import CONF_IP_ADDRESS
from homeassistant.data_entry_flow import FlowResultType

from custom_components.elegoo_printer.config_flow import ElegooOptionsFlowHandler
from custom_components.elegoo_printer.const import (
    CONF_ALLOW_PRINTER_OFFLINE,
    CONF_CAMERA_ENABLED,
    CONF_RTSP_TRANSPORT,
)


@pytest.mark.parametrize("correct_invalid_input", [False, True])
async def test_jupiter2_options_submit_through_form_step(
    *,
    correct_invalid_input: bool,
) -> None:
    """Follow the returned step ID to save changes, including after an error."""
    entry = MagicMock()
    entry.data = {
        "name": "Jupiter 2",
        "model": "Jupiter 2",
        "id": "test-jupiter-board",
        "ip_address": "192.0.2.10",
        "transport_type": "jupiter_http",
        "protocol_version": "V1",
        "protocol": "V1",
    }
    entry.options = {}
    flow = ElegooOptionsFlowHandler(entry)
    flow.hass = MagicMock()
    flow.hass.config_entries.async_get_known_entry.return_value = entry
    flow.flow_id = "jupiter-options-test"
    flow.handler = "elegoo_printer"
    form = await flow.async_step_init()
    assert form["type"] == FlowResultType.FORM
    assert form["step_id"] == "jupiter2_options"

    changes = {
        CONF_IP_ADDRESS: "192.0.2.20",
        CONF_CAMERA_ENABLED: True,
        CONF_ALLOW_PRINTER_OFFLINE: True,
        CONF_RTSP_TRANSPORT: "udp",
    }
    if correct_invalid_input:
        submit = getattr(flow, f"async_step_{form['step_id']}")
        form = await submit({**changes, CONF_IP_ADDRESS: " "})
        assert form["type"] == FlowResultType.FORM
        assert form["errors"][CONF_IP_ADDRESS] == "manual_ip_no_valid_ip"

    submit = getattr(flow, f"async_step_{form['step_id']}")
    result = await submit(form["data_schema"](changes))
    assert result["type"] == FlowResultType.CREATE_ENTRY
    for key, value in changes.items():
        assert result["data"][key] == value
    assert result["data"]["id"] == entry.data["id"]
    assert result["data"]["transport_type"] == "jupiter_http"
