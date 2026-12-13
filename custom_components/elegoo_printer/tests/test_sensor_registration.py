"""Tests for sensor registration logic."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

import pytest

from custom_components.elegoo_printer.definitions import (
    _FDM_PRINT_STATUS_OPTIONS,
    _RESIN_PRINT_STATUS_OPTIONS,
    PRINTER_STATUS_CANVAS,
    PRINTER_STATUS_CC2_GCODE_FILAMENT,
    PRINTER_STATUS_FDM,
    PRINTER_STATUS_FDM_CURRENT_EXTRUSION,
    PRINTER_STATUS_FDM_TOTAL_EXTRUSION,
    PRINTER_STATUS_GCODE_PROXY_FILAMENT,
    PRINTER_STATUS_RESIN,
)
from custom_components.elegoo_printer.sdcp.models.enums import (
    PrinterType,
    ProtocolVersion,
)
from custom_components.elegoo_printer.sensor import async_setup_entry

CANVAS_KEYS = {desc.key for desc in PRINTER_STATUS_CANVAS}
CURRENT_EXTRUSION_KEYS = {desc.key for desc in PRINTER_STATUS_FDM_CURRENT_EXTRUSION}
TOTAL_EXTRUSION_KEYS = {desc.key for desc in PRINTER_STATUS_FDM_TOTAL_EXTRUSION}
GCODE_FILAMENT_KEYS = {desc.key for desc in PRINTER_STATUS_CC2_GCODE_FILAMENT}
GCODE_PROXY_FILAMENT_KEYS = {desc.key for desc in PRINTER_STATUS_GCODE_PROXY_FILAMENT}


class _FakeSensor:
    """Stand-in for ElegooPrinterSensor that skips HA entity initialisation."""

    def __init__(self, coordinator: object, entity_description: object) -> None:
        self.entity_description = entity_description


def _registered_keys(
    printer_type: PrinterType | None,
    protocol_version: ProtocolVersion,
    *,
    open_centauri: bool,
    has_canvas: bool = False,
    config_data: dict | None = None,
) -> set[str]:
    """Call the real async_setup_entry and return the set of registered sensor keys."""
    printer = MagicMock()
    printer.printer_type = printer_type
    printer.protocol_version = protocol_version
    printer.open_centauri = open_centauri
    printer.has_canvas = has_canvas
    printer.has_vat_heater = False

    coordinator = MagicMock()
    coordinator.config_entry.runtime_data.api.printer = printer

    entry = MagicMock()
    entry.runtime_data.coordinator = coordinator
    entry.data = config_data or {}
    entry.options = {}

    async_add_entities = MagicMock()

    with patch(
        "custom_components.elegoo_printer.sensor.ElegooPrinterSensor",
        _FakeSensor,
    ):
        asyncio.run(async_setup_entry(MagicMock(), entry, async_add_entities))

    async_add_entities.assert_called_once()
    entities = async_add_entities.call_args[0][0]
    return {e.entity_description.key for e in entities}


class TestExtrusionSensorDefinitions:
    """Verify the sensor tuples contain the expected keys."""

    def test_current_extrusion_key(self) -> None:
        """Verify current_extrusion is in the current-extrusion tuple."""
        assert "current_extrusion" in CURRENT_EXTRUSION_KEYS

    def test_total_extrusion_key(self) -> None:
        """Verify total_extrusion is in the total-extrusion tuple."""
        assert "total_extrusion" in TOTAL_EXTRUSION_KEYS

    def test_no_overlap(self) -> None:
        """Verify the two tuples have no overlapping sensor keys."""
        assert CURRENT_EXTRUSION_KEYS.isdisjoint(TOTAL_EXTRUSION_KEYS)


class TestCurrentExtrusionGating:
    """Test current_extrusion sensor inclusion via async_setup_entry."""

    @pytest.mark.parametrize(
        ("printer_type", "protocol_version", "open_centauri", "expected"),
        [
            (PrinterType.FDM, ProtocolVersion.CC2, False, True),
            (PrinterType.FDM, ProtocolVersion.CC2, True, True),
            (PrinterType.FDM, ProtocolVersion.V3, True, True),
            (PrinterType.FDM, ProtocolVersion.V1, True, True),
            (PrinterType.FDM, ProtocolVersion.V3, False, False),
            (PrinterType.FDM, ProtocolVersion.V1, False, False),
            (PrinterType.RESIN, ProtocolVersion.V3, False, False),
            (PrinterType.RESIN, ProtocolVersion.CC2, False, False),
            (None, ProtocolVersion.V3, False, False),
            (None, ProtocolVersion.CC2, False, False),
            (None, ProtocolVersion.V1, False, False),
        ],
    )
    def test_current_extrusion_gating(
        self,
        printer_type: PrinterType | None,
        protocol_version: ProtocolVersion,
        open_centauri: bool,  # noqa: FBT001
        expected: bool,  # noqa: FBT001
    ) -> None:
        """Test current_extrusion inclusion for various printer configurations."""
        keys = _registered_keys(
            printer_type, protocol_version, open_centauri=open_centauri
        )
        assert CURRENT_EXTRUSION_KEYS.issubset(keys) == expected


class TestTotalExtrusionGating:
    """Test total_extrusion sensor inclusion via async_setup_entry."""

    @pytest.mark.parametrize(
        ("printer_type", "protocol_version", "open_centauri", "expected"),
        [
            # Open Centauri FDM — only case that gets total_extrusion
            (PrinterType.FDM, ProtocolVersion.V3, True, True),
            (PrinterType.FDM, ProtocolVersion.V1, True, True),
            (PrinterType.FDM, ProtocolVersion.CC2, True, True),
            # CC2 without Open Centauri — should NOT get total_extrusion
            (PrinterType.FDM, ProtocolVersion.CC2, False, False),
            # Non-Open-Centauri, non-CC2
            (PrinterType.FDM, ProtocolVersion.V3, False, False),
            (PrinterType.FDM, ProtocolVersion.V1, False, False),
            # Resin — never
            (PrinterType.RESIN, ProtocolVersion.V3, True, False),
            (PrinterType.RESIN, ProtocolVersion.CC2, False, False),
            # Unknown printer type — never
            (None, ProtocolVersion.V3, False, False),
            (None, ProtocolVersion.CC2, False, False),
            (None, ProtocolVersion.V1, False, False),
        ],
    )
    def test_total_extrusion_gating(
        self,
        printer_type: PrinterType | None,
        protocol_version: ProtocolVersion,
        open_centauri: bool,  # noqa: FBT001
        expected: bool,  # noqa: FBT001
    ) -> None:
        """Test total_extrusion inclusion for various printer configurations."""
        keys = _registered_keys(
            printer_type, protocol_version, open_centauri=open_centauri
        )
        assert TOTAL_EXTRUSION_KEYS.issubset(keys) == expected


class TestGcodeFilamentGating:
    """Test gcode filament sensor inclusion via async_setup_entry."""

    @pytest.mark.parametrize(
        ("printer_type", "protocol_version", "open_centauri", "expected"),
        [
            # CC2 FDM — included
            (PrinterType.FDM, ProtocolVersion.CC2, False, True),
            (PrinterType.FDM, ProtocolVersion.CC2, True, True),
            # Non-CC2 FDM — excluded
            (PrinterType.FDM, ProtocolVersion.V3, False, False),
            (PrinterType.FDM, ProtocolVersion.V3, True, False),
            (PrinterType.FDM, ProtocolVersion.V1, False, False),
            (PrinterType.FDM, ProtocolVersion.V1, True, False),
            # Resin — excluded
            (PrinterType.RESIN, ProtocolVersion.CC2, False, False),
            (PrinterType.RESIN, ProtocolVersion.V3, False, False),
            # Unknown printer type — excluded
            (None, ProtocolVersion.CC2, False, False),
            (None, ProtocolVersion.V3, False, False),
            (None, ProtocolVersion.V1, False, False),
        ],
    )
    def test_gcode_filament_gating(
        self,
        printer_type: PrinterType | None,
        protocol_version: ProtocolVersion,
        open_centauri: bool,  # noqa: FBT001
        expected: bool,  # noqa: FBT001
    ) -> None:
        """Test gcode filament sensor inclusion for various printer configurations."""
        keys = _registered_keys(
            printer_type, protocol_version, open_centauri=open_centauri
        )
        assert GCODE_FILAMENT_KEYS.issubset(keys) == expected


class TestGcodeProxyFilamentGating:
    """
    Per-slot filament sensors exist when the integration has a source for them.

    The source is the gcode proxy when its URL is set, otherwise the printer's
    own G-code (CC2 and V3/WebSocket FDM printers) unless the download option
    is off. The option defaults to on, so it counts as on when missing.
    """

    def test_proxy_sensors_present_when_configured(self) -> None:
        """CC2 FDM with proxy URL includes proxy sensors."""
        keys = _registered_keys(
            PrinterType.FDM,
            ProtocolVersion.CC2,
            open_centauri=False,
            config_data={"gcode_proxy_url": "http://192.168.1.100"},
        )
        assert GCODE_PROXY_FILAMENT_KEYS.issubset(keys)

    @pytest.mark.parametrize("protocol", [ProtocolVersion.CC2, ProtocolVersion.V3])
    def test_present_without_proxy_when_the_option_is_missing(
        self, protocol: ProtocolVersion
    ) -> None:
        """An entry without the option reads G-code from the printer (on by default)."""
        keys = _registered_keys(PrinterType.FDM, protocol, open_centauri=False)
        assert GCODE_PROXY_FILAMENT_KEYS.issubset(keys)

    @pytest.mark.parametrize("protocol", [ProtocolVersion.CC2, ProtocolVersion.V3])
    def test_present_without_proxy_when_the_option_is_on(
        self, protocol: ProtocolVersion
    ) -> None:
        """The option ticked, no proxy URL: the printer download fills them."""
        keys = _registered_keys(
            PrinterType.FDM,
            protocol,
            open_centauri=False,
            config_data={"gcode_printer_download": True},
        )
        assert GCODE_PROXY_FILAMENT_KEYS.issubset(keys)

    @pytest.mark.parametrize("protocol", [ProtocolVersion.CC2, ProtocolVersion.V3])
    def test_absent_without_proxy_when_the_option_is_off(
        self, protocol: ProtocolVersion
    ) -> None:
        """The option unticked, no proxy URL: no source, no sensors."""
        keys = _registered_keys(
            PrinterType.FDM,
            protocol,
            open_centauri=False,
            config_data={"gcode_printer_download": False},
        )
        assert not GCODE_PROXY_FILAMENT_KEYS.issubset(keys)

    def test_present_with_proxy_when_the_option_is_off(self) -> None:
        """The proxy is a source of its own; the download option does not apply."""
        keys = _registered_keys(
            PrinterType.FDM,
            ProtocolVersion.CC2,
            open_centauri=False,
            config_data={
                "gcode_proxy_url": "http://192.168.1.100",
                "gcode_printer_download": False,
            },
        )
        assert GCODE_PROXY_FILAMENT_KEYS.issubset(keys)

    def test_absent_for_v1_mqtt_fdm_without_proxy(self) -> None:
        """SDCP-over-MQTT printers have no download, so no source."""
        keys = _registered_keys(
            PrinterType.FDM, ProtocolVersion.V1, open_centauri=False
        )
        assert not GCODE_PROXY_FILAMENT_KEYS.issubset(keys)

    def test_proxy_sensors_present_for_v3_fdm(self) -> None:
        """V3/WebSocket FDM (CC1) with proxy URL includes proxy sensors."""
        keys = _registered_keys(
            PrinterType.FDM,
            ProtocolVersion.V3,
            open_centauri=False,
            config_data={"gcode_proxy_url": "http://192.168.1.100"},
        )
        assert GCODE_PROXY_FILAMENT_KEYS.issubset(keys)

    def test_proxy_sensors_absent_for_resin(self) -> None:
        """Resin printers never include proxy filament sensors."""
        keys = _registered_keys(
            PrinterType.RESIN,
            ProtocolVersion.V3,
            open_centauri=False,
            config_data={"gcode_proxy_url": "http://192.168.1.100"},
        )
        assert not GCODE_PROXY_FILAMENT_KEYS.issubset(keys)

    def test_proxy_sensors_absent_for_empty_url(self) -> None:
        """An empty proxy URL is no proxy: with the download off, no sensors."""
        keys = _registered_keys(
            PrinterType.FDM,
            ProtocolVersion.CC2,
            open_centauri=False,
            config_data={"gcode_proxy_url": "", "gcode_printer_download": False},
        )
        assert not GCODE_PROXY_FILAMENT_KEYS.issubset(keys)


class TestPrintStatusOptionsScoping:
    """Verify print_status sensor has per-type options."""

    def test_fdm_has_all_states(self) -> None:
        """FDM print_status options include FDM-only states."""
        fdm_sensor = next(d for d in PRINTER_STATUS_FDM if d.key == "print_status")
        assert "resonance_testing" in fdm_sensor.options
        assert "auto_feeding" in fdm_sensor.options
        assert fdm_sensor.options == _FDM_PRINT_STATUS_OPTIONS

    def test_resin_excludes_fdm_states(self) -> None:
        """Resin print_status options exclude FDM-only states."""
        resin_sensor = next(d for d in PRINTER_STATUS_RESIN if d.key == "print_status")
        assert "resonance_testing" not in resin_sensor.options
        assert "auto_feeding" not in resin_sensor.options
        assert resin_sensor.options == _RESIN_PRINT_STATUS_OPTIONS

    def test_resin_options_subset_of_fdm(self) -> None:
        """Every resin option is also a valid FDM option."""
        assert set(_RESIN_PRINT_STATUS_OPTIONS).issubset(_FDM_PRINT_STATUS_OPTIONS)


class TestCanvasGating:
    """Test Canvas sensor inclusion via async_setup_entry."""

    def test_canvas_keys_include_active_tray_id(self) -> None:
        """Verify active_tray_id is in the Canvas sensor tuple."""
        assert "active_tray_id" in CANVAS_KEYS

    @pytest.mark.parametrize(
        ("printer_type", "protocol_version", "has_canvas", "expected"),
        [
            (PrinterType.FDM, ProtocolVersion.CC2, True, True),
            (PrinterType.FDM, ProtocolVersion.V3, True, True),
            (PrinterType.FDM, ProtocolVersion.V1, True, True),
            (PrinterType.FDM, ProtocolVersion.CC2, False, False),
            (PrinterType.FDM, ProtocolVersion.V3, False, False),
            (PrinterType.FDM, ProtocolVersion.V1, False, False),
            (PrinterType.RESIN, ProtocolVersion.V3, True, False),
            (PrinterType.RESIN, ProtocolVersion.CC2, True, False),
            (None, ProtocolVersion.CC2, True, False),
            (None, ProtocolVersion.V3, True, False),
        ],
    )
    def test_canvas_gating(
        self,
        printer_type: PrinterType | None,
        protocol_version: ProtocolVersion,
        has_canvas: bool,  # noqa: FBT001
        expected: bool,  # noqa: FBT001
    ) -> None:
        """Test Canvas sensor inclusion for various printer configurations."""
        keys = _registered_keys(
            printer_type,
            protocol_version,
            open_centauri=False,
            has_canvas=has_canvas,
        )
        assert CANVAS_KEYS.issubset(keys) == expected
