"""The debug log of a printer's configuration leaves out its access code."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import patch

from custom_components.elegoo_printer.const import CONF_CC2_ACCESS_CODE
from custom_components.elegoo_printer.tests.test_offline_setup_api import (
    _config,
    _create_unreachable,
)

if TYPE_CHECKING:
    import pytest

ACCESS_CODE = "secret-code-4821"


async def test_configuration_debug_log_redacts_the_access_code(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Debug logs get pasted into issues, so the code must not be in them.

    The printer's name and address are still logged, so the line stays useful.
    """
    logger = logging.getLogger("custom_components.elegoo_printer.test_redaction")
    config = _config(
        model="Centauri Carbon 2",
        protocol_version="CC2",
        transport_type="cc2_mqtt",
        **{CONF_CC2_ACCESS_CODE: ACCESS_CODE},
    )

    with (
        caplog.at_level(logging.DEBUG, logger=logger.name),
        patch("asyncio.open_connection", side_effect=ConnectionRefusedError),
    ):
        await _create_unreachable(config, logger)

    configuration_lines = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("CONFIGURATION")
    ]
    assert configuration_lines
    assert all(ACCESS_CODE not in line for line in configuration_lines)
    assert any("10.0.0.9" in line for line in configuration_lines)
    assert ACCESS_CODE not in caplog.text
