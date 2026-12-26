"""
Jupiter 2 ("Elegoo5") status mapping models.

Maps the printer's /info + /status payloads onto the existing
PrinterStatus/PrinterAttributes models used by the rest of the integration.
The numeric code tables are the slicer's Elegoo5_CurrentStatus and
Elegoo5_PrintInfo enums.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

from custom_components.elegoo_printer.sdcp.models.attributes import PrinterAttributes
from custom_components.elegoo_printer.sdcp.models.enums import (
    ElegooMachineStatus,
    ElegooPrintError,
    ElegooPrintStatus,
)
from custom_components.elegoo_printer.sdcp.models.status import (
    PrinterStatus,
    PrintInfo,
    compute_percent_complete,
)

from .const import LOGGER

if TYPE_CHECKING:
    from custom_components.elegoo_printer.sdcp.models.enums import PrinterType


# Elegoo5_CurrentStatus (from /status: status.CurrentStatus)
JUPITER5_CURRENT_IDLE = 0
JUPITER5_CURRENT_PRINTING = 1
JUPITER5_CURRENT_TRANSFERRING = 2
JUPITER5_CURRENT_EXPOSURE_TEST = 3
JUPITER5_CURRENT_DEVICE_SELF_CHECK = 4
JUPITER5_CURRENT_COPY_FILE = 5

# Elegoo5_PrintInfo (from /status: status.PrintInfo.Status)
JUPITER5_PRINT_IDLE = 0
JUPITER5_PRINT_PREPARE = 1
JUPITER5_PRINT_PEL = 2
JUPITER5_PRINT_LIFT = 3
JUPITER5_PRINT_LOWER = 4
JUPITER5_PRINT_PAUSING = 5
JUPITER5_PRINT_PAUSED = 6
JUPITER5_PRINT_STOPPING = 7
JUPITER5_PRINT_UNKNOWN1 = 8
JUPITER5_PRINT_COMPLETED = 9
JUPITER5_PRINT_UNKNOWN2 = 10
JUPITER5_PRINT_DEVICE_SELF_CHECK = 11
JUPITER5_PRINT_WARNING = 12
JUPITER5_PRINT_FEEDING = 13
JUPITER5_PRINT_EXPOSURE = 14


class JupiterStatusMapper:
    """Maps Jupiter 2 status format to PrinterStatus."""

    # Map the printer's CurrentStatus codes to ElegooMachineStatus
    MACHINE_STATUS_MAP: ClassVar[dict[int, ElegooMachineStatus]] = {
        JUPITER5_CURRENT_IDLE: ElegooMachineStatus.IDLE,
        JUPITER5_CURRENT_PRINTING: ElegooMachineStatus.PRINTING,
        JUPITER5_CURRENT_TRANSFERRING: ElegooMachineStatus.FILE_TRANSFERRING,
        JUPITER5_CURRENT_EXPOSURE_TEST: ElegooMachineStatus.EXPOSURE_TESTING,
        JUPITER5_CURRENT_DEVICE_SELF_CHECK: ElegooMachineStatus.DEVICES_TESTING,
        JUPITER5_CURRENT_COPY_FILE: ElegooMachineStatus.FILE_TRANSFERRING,
    }

    # Map the printer's PrintInfo.Status codes to ElegooPrintStatus.
    # Follows the slicer's elegoo5StatusToLycheeStatus mapping, re-expressed
    # against this integration's resin status table.
    PRINT_STATUS_MAP: ClassVar[dict[int, ElegooPrintStatus]] = {
        JUPITER5_PRINT_IDLE: ElegooPrintStatus.IDLE,
        JUPITER5_PRINT_PREPARE: ElegooPrintStatus.LOADING,
        JUPITER5_PRINT_PEL: ElegooPrintStatus.DROPPING,
        JUPITER5_PRINT_LIFT: ElegooPrintStatus.LIFTING,
        JUPITER5_PRINT_LOWER: ElegooPrintStatus.LOADING,
        JUPITER5_PRINT_PAUSING: ElegooPrintStatus.PAUSING,
        JUPITER5_PRINT_PAUSED: ElegooPrintStatus.PAUSED,
        JUPITER5_PRINT_STOPPING: ElegooPrintStatus.STOPPING,
        JUPITER5_PRINT_UNKNOWN1: ElegooPrintStatus.STOPPED,
        JUPITER5_PRINT_COMPLETED: ElegooPrintStatus.COMPLETE,
        JUPITER5_PRINT_UNKNOWN2: ElegooPrintStatus.UNRECOGNIZED,
        JUPITER5_PRINT_DEVICE_SELF_CHECK: ElegooPrintStatus.HOMING,
        JUPITER5_PRINT_WARNING: ElegooPrintStatus.UNRECOGNIZED,
        JUPITER5_PRINT_FEEDING: ElegooPrintStatus.LOADING,
        JUPITER5_PRINT_EXPOSURE: ElegooPrintStatus.PRINTING,
    }

    @classmethod
    def map_status(
        cls,
        info: dict[str, Any],  # noqa: ARG003
        status: dict[str, Any],
        printer_type: PrinterType | None = None,
    ) -> PrinterStatus:
        """
        Map /info + /status payloads to a PrinterStatus.

        Arguments:
            info: The parsed GET /info response.
            status: The parsed GET /status response.
            printer_type: The type of printer (for progress computation).

        Returns:
            A PrinterStatus object compatible with the existing integration.

        """
        printer = status.get("status") or {}

        result = PrinterStatus()

        # Machine status: CurrentStatus is a single int, not an SDCP list.
        current_status = printer.get("CurrentStatus", JUPITER5_CURRENT_IDLE)
        if not isinstance(current_status, int):
            current_status = JUPITER5_CURRENT_IDLE
        result.current_status = cls.MACHINE_STATUS_MAP.get(
            current_status, ElegooMachineStatus.IDLE
        )

        # Temperatures: the API always sends raw Celsius. Report Celsius to
        # HA and let HA's sensor auto-conversion handle the user's locale.
        # Converting here causes double conversion (29 C -> 84.2 F -> 183.6 F).
        tank_heater = printer.get("TankHeater")
        if tank_heater is not None:
            result.heat_status = int(tank_heater)

        temp_resin = printer.get("TempOfResin")
        if isinstance(temp_resin, (int, float)):
            result.temp_of_tank = float(temp_resin)
        temp_target = printer.get("TempOfResinTarget")
        if isinstance(temp_target, (int, float)):
            result.temp_target_tank = float(temp_target)
        temp_uvled = printer.get("TempOfUVLED")
        if isinstance(temp_uvled, (int, float)):
            result.temp_of_uvled = float(temp_uvled)

        # Chamber light (read-only; no local control endpoint on this firmware)
        result.light = int(printer.get("Light", 0))

        # Release film (FEP) usage count from /status
        result.release_film = int(printer.get("ReleaseFilm", 0))

        result.print_info = cls._map_print_info(printer, printer_type)

        return result

    @classmethod
    def _map_print_info(
        cls,
        printer: dict[str, Any],
        printer_type: PrinterType | None = None,
    ) -> PrintInfo:
        """
        Map the PrintInfo block of the /status payload to a PrintInfo.

        Arguments:
            printer: The "status" block of the parsed GET /status response.
            printer_type: The type of printer.

        Returns:
            A PrintInfo object.

        """
        raw = printer.get("PrintInfo") or {}
        if not isinstance(raw, dict):
            raw = {}

        result = PrintInfo()

        # Sub-status
        raw_status = raw.get("Status", JUPITER5_PRINT_IDLE)
        if not isinstance(raw_status, int):
            raw_status = JUPITER5_PRINT_IDLE
        result.status = cls.PRINT_STATUS_MAP.get(raw_status, ElegooPrintStatus.IDLE)
        if raw_status in (JUPITER5_PRINT_UNKNOWN2, JUPITER5_PRINT_WARNING):
            LOGGER.warning(
                "Jupiter 2 reported an unrecognised print status: %s", raw_status
            )

        # Layers
        result.current_layer = raw.get("CurrentLayer")
        result.total_layers = raw.get("TotalLayer")
        if result.current_layer is not None and result.total_layers is not None:
            result.remaining_layers = max(0, result.total_layers - result.current_layer)

        # Time: the printer reports seconds; PrintInfo holds milliseconds.
        current_ticks = raw.get("CurrentTicks")
        left_ticks = raw.get("LeftTicks")
        if current_ticks is not None:
            result.current_ticks = int(current_ticks) * 1000
        if left_ticks is not None:
            result.remaining_ticks = int(left_ticks) * 1000
        if result.current_ticks is not None and result.remaining_ticks is not None:
            result.total_ticks = result.current_ticks + result.remaining_ticks

        # Progress
        result.progress = None
        # Lower shares the LOADING display label with preparation, but it
        # occurs during the print cycle. Treat only this raw state as active
        # for progress, retaining the shared helper's bounds and idle guard.
        progress_status = (
            ElegooPrintStatus.PRINTING
            if raw_status == JUPITER5_PRINT_LOWER
            else result.status
        )
        result.percent_complete = compute_percent_complete(
            progress_status,
            printer_type,
            result.progress,
            result.current_layer,
            result.total_layers,
        )

        result.filename = raw.get("Filename")
        if result.filename and not result.task_id:
            # No task ids on this protocol: a stable id from the file name
            # keeps the current job identifiable across polls.
            result.task_id = f"jupiter2_{hash(result.filename) & 0xFFFFFFFF:08x}"

        result.error_number = ElegooPrintError.from_int(0)
        return result

    @classmethod
    def map_attributes(
        cls,
        info: dict[str, Any],
        printer: Any,
        free_space: int | None = None,
    ) -> PrinterAttributes:
        """
        Map the /info payload to a PrinterAttributes (identity fields).

        Arguments:
            info: The parsed GET /info response.
            printer: The Printer instance being updated (source of fallbacks).
            free_space: Available storage in bytes (from GET /api/space).

        Returns:
            A PrinterAttributes object.

        """
        name = info.get("name") or (printer.name if printer else "") or ""
        model = (printer.model if printer else "") or "Jupiter 2"
        mainboard_id = str(info.get("id") or (printer.id if printer else "") or "")
        firmware = str(
            info.get("firmware") or (printer.firmware if printer else "") or ""
        )
        fep_count = int(info.get("FEPcount", 0))

        attrs_dict = {
            "Attributes": {
                "Name": name,
                "MachineName": model,
                "BrandName": "ELEGOO",
                "ProtocolVersion": "V1",
                "FirmwareVersion": firmware,
                "MainboardIP": (printer.ip_address if printer else "") or "",
                "MainboardID": mainboard_id,
                "SDCPStatus": 1,  # We are talking to it; that is connected.
                "CameraStatus": 1 if info.get("camera") else 0,
                # Release film (FEP) — FEPcount is the total uses so far.
                "ReleaseFilmMax": fep_count,
                # The Jupiter 2 RTSP server (v4l2rtspserver) accepts one
                # concurrent stream. Setting max=1 / connected=0 keeps the
                # camera layer's _is_over_capacity() check from always
                # returning True (0 >= 0). Keys must match the SDCP
                # PrinterAttributes field names exactly.
                "MaximumVideoStreamAllowed": 1,
                "NumberOfVideoStreamConnected": 0,
                # GET /api/space reports bytes; the shared model/sensor uses bits.
                "RemainingMemory": free_space * 8 if free_space is not None else 0,
            }
        }
        return PrinterAttributes(attrs_dict)
