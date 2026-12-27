"""Tests for Jupiter 2 status mapping."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import UnitOfInformation, UnitOfTime
from homeassistant.util.unit_conversion import InformationConverter

from custom_components.elegoo_printer.binary_sensor import ElegooPrinterBinarySensor
from custom_components.elegoo_printer.definitions import (
    PRINTER_ATTRIBUTES_COMMON,
    PRINTER_BINARY_STATUS_JUPITER_LIGHT,
    PRINTER_STATUS_RESIN,
    _format_print_duration,
)
from custom_components.elegoo_printer.jupiter2.models import (
    JUPITER5_CURRENT_COPY_FILE,
    JUPITER5_CURRENT_DEVICE_SELF_CHECK,
    JUPITER5_CURRENT_EXPOSURE_TEST,
    JUPITER5_CURRENT_IDLE,
    JUPITER5_CURRENT_PRINTING,
    JUPITER5_CURRENT_TRANSFERRING,
    JUPITER5_PRINT_COMPLETED,
    JUPITER5_PRINT_DEVICE_SELF_CHECK,
    JUPITER5_PRINT_EXPOSURE,
    JUPITER5_PRINT_FEEDING,
    JUPITER5_PRINT_IDLE,
    JUPITER5_PRINT_LIFT,
    JUPITER5_PRINT_LOWER,
    JUPITER5_PRINT_PAUSED,
    JUPITER5_PRINT_PAUSING,
    JUPITER5_PRINT_PEL,
    JUPITER5_PRINT_PREPARE,
    JUPITER5_PRINT_STOPPING,
    JUPITER5_PRINT_UNKNOWN1,
    JUPITER5_PRINT_UNKNOWN2,
    JUPITER5_PRINT_WARNING,
    JupiterStatusMapper,
)
from custom_components.elegoo_printer.sdcp.models.enums import (
    ElegooMachineStatus,
    ElegooPrintStatus,
    PrinterType,
    ProtocolVersion,
    TransportType,
)
from custom_components.elegoo_printer.sensor import (
    ElegooPrinterSensor,
    async_setup_entry,
)


def _make_status_info(current_status: int, *, fep_count: int | None = None) -> dict:
    """Build a minimal /info response."""
    info: dict = {"success": True, "id": "test-id", "name": "Test Jupiter 2"}
    if fep_count is not None:
        info["FEPcount"] = fep_count
    return info


def _make_status_resp(status_block: dict) -> dict:
    """Build a minimal /status response."""
    return {"success": True, "status": status_block}


class TestMachineStatusMapping:
    """Test the machine status code mapping."""

    def _map_machine(self, current_status: int) -> ElegooMachineStatus:
        info = _make_status_info(0)
        status = _make_status_resp({"CurrentStatus": current_status})
        result = JupiterStatusMapper.map_status(info, status)
        return result.current_status

    def test_idle(self):
        assert self._map_machine(JUPITER5_CURRENT_IDLE) == ElegooMachineStatus.IDLE

    def test_printing(self):
        assert (
            self._map_machine(JUPITER5_CURRENT_PRINTING) == ElegooMachineStatus.PRINTING
        )

    def test_transferring(self):
        assert (
            self._map_machine(JUPITER5_CURRENT_TRANSFERRING)
            == ElegooMachineStatus.FILE_TRANSFERRING
        )

    def test_exposure_test(self):
        assert (
            self._map_machine(JUPITER5_CURRENT_EXPOSURE_TEST)
            == ElegooMachineStatus.EXPOSURE_TESTING
        )

    def test_device_self_check(self):
        assert (
            self._map_machine(JUPITER5_CURRENT_DEVICE_SELF_CHECK)
            == ElegooMachineStatus.DEVICES_TESTING
        )

    def test_copy_file(self):
        assert (
            self._map_machine(JUPITER5_CURRENT_COPY_FILE)
            == ElegooMachineStatus.FILE_TRANSFERRING
        )

    def test_unknown_status_defaults_to_idle(self):
        assert self._map_machine(99) == ElegooMachineStatus.IDLE


@pytest.mark.parametrize("code", [JUPITER5_PRINT_UNKNOWN2, JUPITER5_PRINT_WARNING])
def test_warning_state_is_accepted_by_resin_sensor(hass, code):
    """HA's enum validation must accept the mapped warning states."""
    coordinator = MagicMock()
    coordinator.data.status = JupiterStatusMapper.map_status(
        _make_status_info(JUPITER5_CURRENT_IDLE),
        _make_status_resp({"PrintInfo": {"Status": code}}),
        PrinterType.RESIN,
    )
    description = next(
        item for item in PRINTER_STATUS_RESIN if item.key == "print_status"
    )
    sensor = ElegooPrinterSensor(coordinator, description)
    platform = MagicMock(default_language_platform_translations={})
    platform.platform_data.default_language_platform_translations = {}
    sensor.add_to_platform_start(hass, platform, parallel_updates=None)
    assert sensor.device_class == SensorDeviceClass.ENUM
    assert sensor.state == "unrecognized"


class TestPrintStatusMapping:
    """Test the print info status code mapping."""

    def _map_print_status(self, print_status: int) -> ElegooPrintStatus:
        info = _make_status_info(0)
        status = _make_status_resp(
            {
                "CurrentStatus": JUPITER5_CURRENT_IDLE,
                "PrintInfo": {"Status": print_status},
            }
        )
        result = JupiterStatusMapper.map_status(info, status)
        return result.print_info.status

    def test_idle(self):
        assert self._map_print_status(JUPITER5_PRINT_IDLE) == ElegooPrintStatus.IDLE

    def test_prepare(self):
        assert (
            self._map_print_status(JUPITER5_PRINT_PREPARE) == ElegooPrintStatus.LOADING
        )

    def test_peel(self):
        assert self._map_print_status(JUPITER5_PRINT_PEL) == ElegooPrintStatus.DROPPING

    def test_lift(self):
        assert self._map_print_status(JUPITER5_PRINT_LIFT) == ElegooPrintStatus.LIFTING

    def test_lower(self):
        assert self._map_print_status(JUPITER5_PRINT_LOWER) == ElegooPrintStatus.LOADING

    def test_pausings(self):
        assert (
            self._map_print_status(JUPITER5_PRINT_PAUSING) == ElegooPrintStatus.PAUSING
        )

    def test_paused(self):
        assert self._map_print_status(JUPITER5_PRINT_PAUSED) == ElegooPrintStatus.PAUSED

    def test_stopping(self):
        assert (
            self._map_print_status(JUPITER5_PRINT_STOPPING)
            == ElegooPrintStatus.STOPPING
        )

    def test_unknown1(self):
        assert (
            self._map_print_status(JUPITER5_PRINT_UNKNOWN1) == ElegooPrintStatus.STOPPED
        )

    def test_completed(self):
        assert (
            self._map_print_status(JUPITER5_PRINT_COMPLETED)
            == ElegooPrintStatus.COMPLETE
        )

    def test_unknown2(self):
        assert (
            self._map_print_status(JUPITER5_PRINT_UNKNOWN2)
            == ElegooPrintStatus.UNRECOGNIZED
        )

    def test_device_self_check(self):
        assert (
            self._map_print_status(JUPITER5_PRINT_DEVICE_SELF_CHECK)
            == ElegooPrintStatus.HOMING
        )

    def test_warning(self):
        assert (
            self._map_print_status(JUPITER5_PRINT_WARNING)
            == ElegooPrintStatus.UNRECOGNIZED
        )

    def test_feeding(self):
        assert (
            self._map_print_status(JUPITER5_PRINT_FEEDING) == ElegooPrintStatus.LOADING
        )

    def test_exposure(self):
        assert (
            self._map_print_status(JUPITER5_PRINT_EXPOSURE)
            == ElegooPrintStatus.PRINTING
        )


@pytest.mark.parametrize(
    ("current_layer", "total_layers", "expected"),
    [
        (25, 100, 25.0),
        (None, 100, None),
        (25, None, None),
        (25, 0, None),
        (-5, 100, 0.0),
        (150, 100, 100.0),
    ],
)
def test_lowering_preserves_valid_progress(current_layer, total_layers, expected):
    """Lowering retains its display label and uses bounded layer progress."""
    result = JupiterStatusMapper.map_status(
        {},
        _make_status_resp(
            {
                "PrintInfo": {
                    "Status": JUPITER5_PRINT_LOWER,
                    "CurrentLayer": current_layer,
                    "TotalLayer": total_layers,
                }
            }
        ),
        PrinterType.RESIN,
    )
    assert result.print_info.status == ElegooPrintStatus.LOADING
    assert result.print_info.percent_complete == expected


@pytest.mark.parametrize(
    "code",
    [
        JUPITER5_PRINT_IDLE,
        JUPITER5_PRINT_PREPARE,
        JUPITER5_PRINT_FEEDING,
        JUPITER5_PRINT_COMPLETED,
    ],
)
def test_inactive_states_do_not_expose_stale_progress(code):
    """Old layer counts must not turn other loading or idle states into progress."""
    result = JupiterStatusMapper.map_status(
        {},
        _make_status_resp(
            {
                "PrintInfo": {
                    "Status": code,
                    "CurrentLayer": 25,
                    "TotalLayer": 100,
                }
            }
        ),
        PrinterType.RESIN,
    )
    assert result.print_info.percent_complete is None


def test_progress_continues_through_lowering_and_clears_when_idle():
    """One layer cycle keeps progress visible until the printer becomes idle."""
    results = [
        JupiterStatusMapper.map_status(
            {},
            _make_status_resp(
                {
                    "PrintInfo": {
                        "Status": code,
                        "CurrentLayer": 25,
                        "TotalLayer": 100,
                    }
                }
            ),
            PrinterType.RESIN,
        ).print_info.percent_complete
        for code in [
            JUPITER5_PRINT_EXPOSURE,
            JUPITER5_PRINT_LIFT,
            JUPITER5_PRINT_LOWER,
            JUPITER5_PRINT_EXPOSURE,
            JUPITER5_PRINT_IDLE,
        ]
    ]
    assert results == [25.0, 25.0, 25.0, 25.0, None]


class TestPrintInfoFields:
    """Test the print info field mapping (layers, ticks, filename)."""

    def test_layers(self):
        info = _make_status_info(0)
        status = _make_status_resp(
            {
                "CurrentStatus": JUPITER5_CURRENT_PRINTING,
                "PrintInfo": {
                    "Status": JUPITER5_PRINT_EXPOSURE,
                    "CurrentLayer": 50,
                    "TotalLayer": 100,
                    "CurrentTicks": 3600,
                    "LeftTicks": 3600,
                    "Filename": "test.ctb",
                },
            }
        )
        result = JupiterStatusMapper.map_status(info, status)
        pi = result.print_info
        assert pi.current_layer == 50
        assert pi.total_layers == 100
        assert pi.remaining_layers == 50
        assert pi.filename == "test.ctb"
        # Ticks are converted from seconds to ms
        assert pi.current_ticks == 3600 * 1000
        assert pi.remaining_ticks == 3600 * 1000
        assert pi.total_ticks == 7200 * 1000

    def test_percent_complete(self):
        info = _make_status_info(0)
        status = _make_status_resp(
            {
                "CurrentStatus": JUPITER5_CURRENT_PRINTING,
                "PrintInfo": {
                    "Status": JUPITER5_PRINT_EXPOSURE,
                    "CurrentLayer": 25,
                    "TotalLayer": 100,
                    "Filename": "test.ctb",
                },
            }
        )
        result = JupiterStatusMapper.map_status(info, status)
        assert result.print_info.percent_complete == 25.0

    def test_task_id_from_filename(self):
        info = _make_status_info(0)
        status = _make_status_resp(
            {
                "CurrentStatus": JUPITER5_CURRENT_PRINTING,
                "PrintInfo": {
                    "Status": JUPITER5_PRINT_EXPOSURE,
                    "Filename": "my-print.ctb",
                },
            }
        )
        result = JupiterStatusMapper.map_status(info, status)
        assert result.print_info.task_id is not None
        assert result.print_info.task_id.startswith("jupiter2_")

    def test_no_filename_no_task_id(self):
        info = _make_status_info(0)
        status = _make_status_resp(
            {
                "CurrentStatus": JUPITER5_CURRENT_IDLE,
                "PrintInfo": {"Status": JUPITER5_PRINT_IDLE},
            }
        )
        result = JupiterStatusMapper.map_status(info, status)
        assert result.print_info.filename is None
        assert result.print_info.task_id is None


class TestTemperatureMapping:
    """Test temperature mapping (always Celsius — HA handles unit conversion)."""

    def test_celsius_passthrough(self):
        """API temps are raw Celsius → passed through unchanged."""
        info = _make_status_info(0)
        status = _make_status_resp(
            {
                "CurrentStatus": JUPITER5_CURRENT_IDLE,
                "TempOfResin": 29,
                "TempOfResinTarget": 30,
                "TempOfUVLED": 29,
                "TankHeater": 1,
            }
        )
        result = JupiterStatusMapper.map_status(info, status)
        assert result.temp_of_tank == 29.0
        assert result.temp_target_tank == 30.0
        assert result.temp_of_uvled == 29.0
        assert result.heat_status == 1

    def test_fahrenheit_flag_ignored(self):
        """
        IsFahrenheit=1 is the printer's display preference.

        API always sends raw Celsius. We report Celsius to HA and let
        HA convert for the user.
        """
        info = _make_status_info(0)
        status = _make_status_resp(
            {
                "CurrentStatus": JUPITER5_CURRENT_IDLE,
                "TempOfResin": 29,
                "TempOfResinTarget": 30,
                "TempOfUVLED": 29,
                "IsFahrenheit": 1,
                "TankHeater": 1,
            }
        )
        result = JupiterStatusMapper.map_status(info, status)
        assert result.temp_of_tank == 29.0
        assert result.temp_target_tank == 30.0
        assert result.temp_of_uvled == 29.0
        assert result.heat_status == 1

    def test_no_temps(self):
        """Missing temp fields → defaults stand (0)."""
        info = _make_status_info(0)
        status = _make_status_resp({"CurrentStatus": JUPITER5_CURRENT_IDLE})
        result = JupiterStatusMapper.map_status(info, status)
        assert result.temp_of_tank == 0.0
        assert result.temp_target_tank == 0.0


@pytest.mark.parametrize(
    ("milliseconds", "expected"),
    [
        (None, None),
        (-1, None),
        (0, "0 secs"),
        (1_000, "1 sec"),
        (59_999, "59 secs"),
        (60_000, "1 min"),
        (2_400_000, "40 mins"),
        (3_599_000, "59 mins 59 secs"),
        (3_600_000, "1 hr"),
        (3_601_000, "1 hr 1 sec"),
        (3_661_000, "1 hr 1 min 1 sec"),
        (6_000_000, "1 hr 40 mins"),
        (90_125_000, "25 hrs 2 mins 5 secs"),
    ],
)
def test_print_duration(milliseconds, expected):
    """Show nonzero parts only, without rolling long prints into days."""
    assert _format_print_duration(milliseconds) == expected


async def _print_time_sensors(transport):
    """Register the real HA sensors for a resin printer."""
    entry = MagicMock()
    coordinator = entry.runtime_data.coordinator
    printer = coordinator.config_entry.runtime_data.api.printer
    printer.printer_type = PrinterType.RESIN
    printer.protocol_version = ProtocolVersion.V3
    printer.transport_type = transport
    coordinator.data.status = JupiterStatusMapper.map_status(
        _make_status_info(0),
        _make_status_resp({"PrintInfo": {"CurrentTicks": 2400, "LeftTicks": 6005}}),
    )
    add_entities = MagicMock()
    await async_setup_entry(MagicMock(), entry, add_entities)
    return {e.entity_description.key: e for e in add_entities.call_args.args[0]}


async def test_jupiter_print_time_sensors():
    """Text states retain numeric totals and leave clock timestamps alone."""
    sensors = await _print_time_sensors(TransportType.JUPITER_HTTP)
    for key, label, seconds in (
        ("current_ticks", "40 mins", 2400),
        ("ticks_remaining", "1 hr 40 mins 5 secs", 6005),
        ("total_ticks", "2 hrs 20 mins 5 secs", 8405),
    ):
        sensor = sensors[key]
        assert sensor.state == label
        assert sensor.unit_of_measurement is None
        assert sensor.state_class is None
        assert sensor.device_class is None
        assert sensor.extra_state_attributes == {
            "minutes": seconds / 60,
            "seconds": seconds,
            "milliseconds": seconds * 1000,
        }
    for key in ("begin_time", "end_time"):
        assert sensors[key].device_class == SensorDeviceClass.TIMESTAMP


async def test_missing_jupiter_duration_clears_numeric_attributes():
    """An unknown time must not report zero or retain the last known totals."""
    sensors = await _print_time_sensors(TransportType.JUPITER_HTTP)
    remaining = sensors["ticks_remaining"]
    remaining.coordinator.data.status.print_info.remaining_ticks = None
    assert remaining.state is None
    assert remaining.extra_state_attributes == {}


async def test_other_printers_keep_numeric_durations():
    """The display change is specific to the Jupiter 2."""
    sensors = await _print_time_sensors(TransportType.WEBSOCKET)
    for key in ("current_ticks", "ticks_remaining", "total_ticks"):
        assert sensors[key].device_class == SensorDeviceClass.DURATION
        assert sensors[key].native_unit_of_measurement == UnitOfTime.MILLISECONDS
        assert sensors[key].suggested_unit_of_measurement == UnitOfTime.MINUTES
    assert float(sensors["current_ticks"].state) == 40


class TestLightStatusMapping:
    """Test the chamber light status mapping (read-only)."""

    def test_chamber_light_displays_on_off(self):
        """Use HA's generic On/Off labels for the lamp's power state."""
        coordinator = MagicMock()
        sensor = ElegooPrinterBinarySensor(
            coordinator, PRINTER_BINARY_STATUS_JUPITER_LIGHT[0]
        )
        assert sensor.device_class is None
        coordinator.data.status.light = 1
        assert sensor.state == "on"
        coordinator.data.status.light = 0
        assert sensor.state == "off"

    def test_light_on(self):
        """Light=1 → status.light == 1."""
        info = _make_status_info(0)
        status = _make_status_resp({"CurrentStatus": JUPITER5_CURRENT_IDLE, "Light": 1})
        result = JupiterStatusMapper.map_status(info, status)
        assert result.light == 1

    def test_light_off(self):
        """Light=0 → status.light == 0."""
        info = _make_status_info(0)
        status = _make_status_resp({"CurrentStatus": JUPITER5_CURRENT_IDLE, "Light": 0})
        result = JupiterStatusMapper.map_status(info, status)
        assert result.light == 0

    def test_light_missing(self):
        """No Light field → default 0."""
        info = _make_status_info(0)
        status = _make_status_resp({"CurrentStatus": JUPITER5_CURRENT_IDLE})
        result = JupiterStatusMapper.map_status(info, status)
        assert result.light == 0


class TestReleaseFilmMapping:
    """Test the release film (FEP) usage mapping."""

    def test_release_film_from_status(self):
        """ReleaseFilm in /status → status.release_film."""
        info = _make_status_info(0)
        status = _make_status_resp(
            {"CurrentStatus": JUPITER5_CURRENT_IDLE, "ReleaseFilm": 22955}
        )
        result = JupiterStatusMapper.map_status(info, status)
        assert result.release_film == 22955

    def test_release_film_missing(self):
        """No ReleaseFilm field → default 0."""
        info = _make_status_info(0)
        status = _make_status_resp({"CurrentStatus": JUPITER5_CURRENT_IDLE})
        result = JupiterStatusMapper.map_status(info, status)
        assert result.release_film == 0


class TestAttributesMapping:
    """Test the PrinterAttributes mapping (FEP max, free space)."""

    def test_fep_count_to_release_film_max(self):
        """FEPcount in /info → attributes.release_film_max."""
        info = _make_status_info(0, fep_count=50000)
        status = _make_status_resp({"CurrentStatus": JUPITER5_CURRENT_IDLE})
        result = JupiterStatusMapper.map_attributes(info, None)
        assert result.release_film_max == 50000

    def test_fep_count_missing(self):
        """No FEPcount → release_film_max defaults to 0."""
        info = _make_status_info(0)
        status = _make_status_resp({"CurrentStatus": JUPITER5_CURRENT_IDLE})
        result = JupiterStatusMapper.map_attributes(info, None)
        assert result.release_film_max == 0

    @pytest.mark.parametrize(
        ("free_bytes", "expected_bits", "expected_gb"),
        [(0, 0, 0), (1, 8, 1e-9), (5210000000, 41680000000, 5.21)],
    )
    def test_free_space_to_remaining_memory(
        self, free_bytes, expected_bits, expected_gb
    ):
        """Byte counts retain their size through the shared bit-based sensor."""
        info = _make_status_info(0)
        result = JupiterStatusMapper.map_attributes(info, None, free_space=free_bytes)
        assert result.remaining_memory == expected_bits
        coordinator = MagicMock()
        coordinator.data.attributes = result
        description = next(
            item for item in PRINTER_ATTRIBUTES_COMMON if item.key == "remaining_memory"
        )
        sensor = ElegooPrinterSensor(coordinator, description)
        assert sensor.native_unit_of_measurement == UnitOfInformation.BITS
        assert InformationConverter.convert(
            sensor.native_value,
            sensor.native_unit_of_measurement,
            UnitOfInformation.GIGABYTES,
        ) == pytest.approx(expected_gb)

    def test_free_space_none(self):
        """free_space=None → remaining_memory defaults to 0."""
        info = _make_status_info(0)
        status = _make_status_resp({"CurrentStatus": JUPITER5_CURRENT_IDLE})
        result = JupiterStatusMapper.map_attributes(info, None, free_space=None)
        assert result.remaining_memory == 0
