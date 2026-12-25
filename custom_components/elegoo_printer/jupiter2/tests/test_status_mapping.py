"""Tests for Jupiter 2 status mapping."""

from __future__ import annotations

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
)


def _make_status_info(current_status: int) -> dict:
    """Build a minimal /info response."""
    return {"success": True, "id": "test-id", "name": "Test Jupiter 2"}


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
    """Test temperature mapping with unit conversion."""

    def test_celsius_passthrough(self):
        """IsFahrenheit=0 → temps passed through as Celsius."""
        info = _make_status_info(0)
        status = _make_status_resp(
            {
                "CurrentStatus": JUPITER5_CURRENT_IDLE,
                "TempOfResin": 29,
                "TempOfResinTarget": 30,
                "TempOfUVLED": 29,
                "IsFahrenheit": 0,
                "TankHeater": 1,
            }
        )
        result = JupiterStatusMapper.map_status(info, status)
        assert result.temp_of_tank == 29.0
        assert result.temp_target_tank == 30.0
        assert result.temp_of_uvled == 29.0
        assert result.heat_status == 1

    def test_celsius_to_fahrenheit(self):
        """IsFahrenheit=1 → raw Celsius temps converted to °F for display."""
        info = _make_status_info(0)
        status = _make_status_resp(
            {
                "CurrentStatus": JUPITER5_CURRENT_IDLE,
                # API always sends Celsius; flag means user prefers °F
                "TempOfResin": 29,
                "TempOfResinTarget": 30,
                "TempOfUVLED": 29,
                "IsFahrenheit": 1,
                "TankHeater": 1,
            }
        )
        result = JupiterStatusMapper.map_status(info, status)
        # 29°C * 9/5 + 32 = 84.2°F
        assert result.temp_of_tank == 84.2
        # 30°C * 9/5 + 32 = 86.0°F
        assert result.temp_target_tank == 86.0
        # 29°C * 9/5 + 32 = 84.2°F
        assert result.temp_of_uvled == 84.2
        assert result.heat_status == 1

    def test_no_temps(self):
        """Missing temp fields → defaults stand (0)."""
        info = _make_status_info(0)
        status = _make_status_resp({"CurrentStatus": JUPITER5_CURRENT_IDLE})
        result = JupiterStatusMapper.map_status(info, status)
        assert result.temp_of_tank == 0.0
        assert result.temp_target_tank == 0.0

    def test_fahrenheit_no_temps(self):
        """IsFahrenheit=1 but no temp values → no conversion, no crash."""
        info = _make_status_info(0)
        status = _make_status_resp(
            {"CurrentStatus": JUPITER5_CURRENT_IDLE, "IsFahrenheit": 1}
        )
        result = JupiterStatusMapper.map_status(info, status)
        assert result.temp_of_tank == 0.0
        assert result.temp_target_tank == 0.0


class TestLightStatusMapping:
    """Test the chamber light status mapping (read-only)."""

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
