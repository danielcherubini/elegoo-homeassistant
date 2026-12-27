"""Elegoo Printer enums."""

from enum import Enum


class TransportType(Enum):
    """
    Represents the transport layer used for communication with the printer.

    Both transports use the SDCP protocol, but differ in how messages are exchanged.

    Attributes:
        WEBSOCKET: SDCP over WebSocket connection (V3 printers).
        MQTT: SDCP over MQTT broker (V1 printers).
        CC2_MQTT: CC2 MQTT protocol (printer runs broker, HA connects to printer).
        JUPITER_HTTP: Jupiter 2 HTTP/JSON API (printer runs HTTP server on port 8080).

    """

    WEBSOCKET = "websocket"
    MQTT = "mqtt"
    CC2_MQTT = "cc2_mqtt"
    JUPITER_HTTP = "jupiter_http"


class ProtocolVersion(Enum):
    """
    Represents the SDCP protocol version supported by the printer.

    Attributes:
        V1: SDCP V1.x - Used by MQTT printers (Neptune, Saturn 3 MQTT).
        V3: SDCP V3.x - Used by WebSocket printers (most FDM/resin printers).
        CC2: CC2 protocol - Used by Centauri Carbon 2 printers (inverted MQTT).

    """

    V1 = "V1"
    V3 = "V3"
    CC2 = "CC2"

    @classmethod
    def from_version_string(cls, version: str | None) -> "ProtocolVersion":
        """
        Determine SDCP protocol version from version string.

        Arguments:
            version: The protocol version string from the printer
                (e.g., "V1.0.0", "V3.0.0").

        Returns:
            ProtocolVersion.V1 if version starts with "V1",
            otherwise ProtocolVersion.V3.

        Note:
            CC2 is detected via discovery response format, not version string.

        """
        if version:
            version_upper = version.upper()
            if version_upper.startswith("V1"):
                return cls.V1
        return cls.V3

    def get_transport_type(self) -> TransportType:
        """
        Get the corresponding transport type for this protocol version.

        Returns:
            TransportType.MQTT for V1, TransportType.WEBSOCKET for V3,
            TransportType.CC2_MQTT for CC2.

        """
        if self == ProtocolVersion.V1:
            return TransportType.MQTT
        if self == ProtocolVersion.CC2:
            return TransportType.CC2_MQTT
        return TransportType.WEBSOCKET


class ElegooMachineStatus(Enum):
    """
    Represents the different status states of an SDCP machine.

    Attributes:
        IDLE: The machine is idle and not performing any task.
        PRINTING: The machine is currently executing a print task.
        FILE_TRANSFERRING: A file transfer is in progress.
        EXPOSURE_TESTING: The machine is performing an exposure test.
        DEVICES_TESTING: The machine is running a device self-check.
        LEVELING: The machine is performing a leveling operation.
        INPUT_SHAPING: The machine is performing input shaping calibration.
        STOPPING: The machine is in the process of stopping.
        STOPPED: The machine has stopped.
        HOMING: The machine is homing its axes.
        LOADING_UNLOADING: The machine is loading or unloading material.
        PID_TUNING: The machine is performing PID tuning.
        RECOVERY: The machine is in recovery mode.

    Example:
        >>> ElegooMachineStatus(0)
        <ElegooMachineStatus.IDLE: 0>
        >>> ElegooMachineStatus.from_int(1)
        <ElegooMachineStatus.PRINTING: 1>

    """

    IDLE = 0
    PRINTING = 1
    FILE_TRANSFERRING = 2
    EXPOSURE_TESTING = 3
    DEVICES_TESTING = 4
    LEVELING = 5
    INPUT_SHAPING = 6
    STOPPING = 7
    STOPPED = 8
    HOMING = 9
    LOADING_UNLOADING = 10
    PID_TUNING = 11
    RECOVERY = 12

    @classmethod
    def from_int(cls, status_int: int) -> "ElegooMachineStatus | None":
        """
        Convert a single integer to an ElegooMachineStatus enum member.

        MQTT printers send CurrentStatus as an integer. This method wraps
        it in a list and calls from_list().

        Arguments:
            status_int: An integer representing the machine status.

        Returns:
            The corresponding ElegooMachineStatus enum member, or None if
            the integer is not a valid status value.

        """
        return cls.from_list([status_int])

    @classmethod
    def from_list(cls, status_list: list[int]) -> "ElegooMachineStatus | None":
        """
        Convert a list of integers to an ElegooMachineStatus enum member.

        WebSocket printers send CurrentStatus as a list like [1].

        Arguments:
            status_list: A list of integers representing print statuses.
                         It is expected to contain only one element.

        Returns:
            The corresponding ElegooMachineStatus enum member, or None if:
            - The list is empty.
            - The list contains more than one element.
            - The integer in the list is not a valid status value.

        """
        if not status_list or len(status_list) != 1:
            return None  # Return None if the list is empty or has more than one element

        status_int = status_list[0]
        try:
            return cls(status_int)
        except ValueError:
            return None


class ElegooPrintStatus(Enum):
    """
    Represents the different status states of a print job.

    Attributes:
        IDLE: The print job is idle and not actively printing.
        HOMING: The printer is resetting or homing its axes.
        DROPPING: The print platform is descending.
        PRINTING: The printer is currently printing.
        LIFTING: The print platform is lifting.
        PAUSING: The printer is in the process of pausing the print job.
        PAUSED: The print job is currently paused.
        STOPPING: The printer is in the process of stopping the print job.
        STOPPED: The print job is stopped.
        COMPLETE: The print job has completed successfully.
        FILE_CHECKING: The printer is currently checking the print file.
        LOADING: The printer is loading filament.
        PREHEATING: The printer is preheating.
        LEVELING: The printer is leveling.

    Example:
        >>> ElegooPrintStatus(0)
        <ElegooPrintStatus.IDLE: 0>
        >>> ElegooPrintStatus.from_int(3)
        <ElegooPrintStatus.PRINTING: 3>

    """

    IDLE = 0
    HOMING = 1
    DROPPING = 2
    PRINTING = 3
    LIFTING = 4
    PAUSING = 5
    PAUSED = 6
    STOPPING = 7
    STOPPED = 8
    COMPLETE = 9
    FILE_CHECKING = 10
    RECOVERY = 12
    PRINTING_RECOVERY = 13
    LOADING = 15
    PREHEATING = 16
    LEVELING = 20

    # FDM-only print sub-status states, reported by Centauri Carbon firmware
    # (source: Elegoo's elegoo-link CC adapter). Values are offset by +100
    # from the wire code so they can never collide with — and never change —
    # the resin table lookups in from_int(); the FDM path resolves wire codes
    # through _FDM_PRINT_STATUS_CODES instead of member values.
    PRINTERS_CHECKING = 111
    RESUMING = 112
    ERROR = 114
    RESONANCE_TESTING = 117
    PRINT_STARTED = 118
    AUTO_LEVELING_COMPLETED = 119
    PREHEATING_COMPLETED = 120
    HOMING_COMPLETED = 121
    RESONANCE_TESTING_COMPLETED = 122
    AUTO_FEEDING = 123
    FILAMENT_UNLOADING = 124
    FILAMENT_UNLOAD_ABNORMAL = 125
    FILAMENT_UNLOAD_PAUSED = 126
    # A code this integration does not know yet (new firmware). Surfaced as
    # its own state so it is visible instead of silently absorbed.
    UNRECOGNIZED = 199

    @classmethod
    def from_int(cls, status_int: int) -> "ElegooPrintStatus | None":
        """
        Converts an integer to an ElegooPrintStatus enum member.

        Arguments:
            status_int: The integer representing the print status.

        Returns:
            The corresponding ElegooPrintStatus enum member, or None if the
            integer is not a valid status value.

        """  # noqa: D401
        if status_int in [18, 19, 21]:
            return cls.LOADING
        if status_int == cls.PRINTING_RECOVERY.value:
            return cls.PRINTING
        try:
            return cls(status_int)
        except ValueError:
            return None

    @classmethod
    def from_fdm_int(cls, status_int: int) -> "ElegooPrintStatus":
        """
        Convert an FDM (Centauri Carbon) print status code to an enum member.

        FDM firmware reports print sub-status from a different code table
        than resin SDCP — the authoritative source is Elegoo's open-source
        elegoo-link adapter (elegoo_fdm_cc_message_adapter.cpp). Every wire
        code maps 1:1 to its own state so nothing the firmware reports is
        hidden from the user; note the firmware parks on lifecycle
        milestones ("preheating completed") for the duration of a job, and
        the machine-level status is the place to look for plain "printing".

        Arguments:
            status_int: The integer print status code from the printer.

        Returns:
            The corresponding ElegooPrintStatus member; codes this table
            does not know yet return UNRECOGNIZED (never None, so the
            sensor can never freeze on a stale state).

        """
        return _FDM_PRINT_STATUS_CODES.get(status_int, cls.UNRECOGNIZED)


# FDM print status code table, mirroring Elegoo's elegoo-link CC adapter
# 1:1. Code 3 ("Exposuring", marked resin-only by Elegoo) has no FDM
# meaning and deliberately surfaces as UNRECOGNIZED if ever sent.
_FDM_PRINT_STATUS_CODES: dict[int, ElegooPrintStatus] = {
    0: ElegooPrintStatus.IDLE,
    1: ElegooPrintStatus.HOMING,
    2: ElegooPrintStatus.DROPPING,  # resin-only per Elegoo
    4: ElegooPrintStatus.LIFTING,  # resin-only per Elegoo
    5: ElegooPrintStatus.PAUSING,
    6: ElegooPrintStatus.PAUSED,
    7: ElegooPrintStatus.STOPPING,
    8: ElegooPrintStatus.STOPPED,
    9: ElegooPrintStatus.COMPLETE,
    10: ElegooPrintStatus.FILE_CHECKING,
    11: ElegooPrintStatus.PRINTERS_CHECKING,
    12: ElegooPrintStatus.RESUMING,
    13: ElegooPrintStatus.PRINTING,
    14: ElegooPrintStatus.ERROR,
    15: ElegooPrintStatus.LEVELING,  # Elegoo: "auto leveling"
    16: ElegooPrintStatus.PREHEATING,
    17: ElegooPrintStatus.RESONANCE_TESTING,
    18: ElegooPrintStatus.PRINT_STARTED,
    19: ElegooPrintStatus.AUTO_LEVELING_COMPLETED,
    20: ElegooPrintStatus.PREHEATING_COMPLETED,
    21: ElegooPrintStatus.HOMING_COMPLETED,
    22: ElegooPrintStatus.RESONANCE_TESTING_COMPLETED,
    23: ElegooPrintStatus.AUTO_FEEDING,
    24: ElegooPrintStatus.FILAMENT_UNLOADING,
    25: ElegooPrintStatus.FILAMENT_UNLOAD_ABNORMAL,
    26: ElegooPrintStatus.FILAMENT_UNLOAD_PAUSED,
}


class ElegooPrintError(Enum):
    """
    Represents the different error states that can occur during printing.

    Attributes:
        NONE: No error has occurred. The print process is normal.
        CHECK: File MD5 checksum check failed, indicating potential file corruption.
        FILEIO: An error occurred while reading the print file.
        INVALID_RESOLUTION: The print file's resolution does not match the printer's
            capabilities.
        UNKNOWN_FORMAT: The printer does not recognize the format of the print file.
        UNKNOWN_MODEL: The print file is intended for a different machine model.

    Example:
        >>> ElegooPrintError(0)
        <ElegooPrintError.NONE: 0>
        >>> ElegooPrintError.from_int(1)
        <ElegooPrintError.CHECK: 1>

    """

    NONE = 0
    CHECK = 1
    FILEIO = 2
    INVALID_RESOLUTION = 3
    UNKNOWN_FORMAT = 4
    UNKNOWN_MODEL = 5

    @classmethod
    def from_int(cls, status_int: int) -> "ElegooPrintError | None":
        """
        Convert an integer to the corresponding ElegooPrintError enum member.

        Returns:
            The matching ElegooPrintError member if the integer is valid, or None if it
            does not correspond to any defined error.

        """
        try:
            return cls(status_int)  # Use cls() to create enum members
        except ValueError:
            return None


class ElegooVideoStatus(Enum):
    """
    Represents a video status.

    Attributes:
        0 - Success
        1 - Exceeded maximum streaming limit
        2 - Camera does not exist
        3 - Unknown error

    Example:
        >>> ElegooVideoStatus(0)
        <ElegooVideoStatus.SUCCESS: 0>
        >>> ElegooVideoStatus.from_int(1)
        <ElegooVideoStatus.EXCEEDED_MAX_STREAMING_LIMIT: 1>

    """

    SUCCESS = 0
    EXCEEDED_MAX_STREAMING_LIMIT = 1
    CAMERA_DOES_NOT_EXIST = 2
    UNKNOWN_ERROR = 3

    @classmethod
    def from_int(cls, status_int: int) -> "ElegooVideoStatus | None":
        """
        Convert an integer to the corresponding ElegooVideoStatus enum member.

        Returns:
            ElegooVideoStatus: The matching enum member if the integer is valid,
            otherwise None.

        """
        try:
            return cls(status_int)
        except ValueError:
            return None


class ElegooErrorStatusReason(Enum):
    """
    Represents the reason for a print job status or error.

    Attributes:
        OK: Normal operation.
        TEMP_ERROR: Over-temperature error for the nozzle or bed.
        FILAMENT_RUNOUT: Filament runout was detected.
        FILAMENT_JAM: A filament jam or clog was detected.
        LEVEL_FAILED: Auto-bed leveling process failed.
        UDISK_REMOVE: USB drive was removed during printing.
        HOME_FAILED_X: Homing failed on the X-axis, likely a motor or endstop issue.
        HOME_FAILED_Z: Homing failed on the Z-axis, likely a motor or endstop issue.
        HOME_FAILED: A general homing failure occurred.
        BED_ADHESION_FAILED: The print detached from the print bed.
        ERROR: A general, unspecified printing exception occurred.
        MOVE_ABNORMAL: An abnormality was detected in motor movement.
        HOME_FAILED_Y: Homing failed on the Y-axis, likely a motor or endstop issue.
        FILE_ERROR: An error occurred while reading the G-code file.
        CAMERA_ERROR: A camera connection error occurred.
        NETWORK_ERROR: A network connection error occurred.
        SERVER_CONNECT_FAILED: Failed to connect to the server.
        DISCONNECT_APP: The controlling application disconnected during the print.
        NOZZLE_TEMP_SENSOR_OFFLINE: The nozzle thermistor is offline or disconnected.
        BED_TEMP_SENSOR_OFFLINE: The bed thermistor is offline or disconnected.
        FILAMENT_ABOUT_TO_RUNOUT: The filament runout sensor tripped. Despite
            the name, this is the code a Centauri Carbon (fw 1.4.49) reports
            in task detail for an actual runout pause: the end of the
            filament has passed the sensor and the printer paused before it
            reached the extruder.

    Example:
        >>> ElegooErrorStatusReason(0)
        <ElegooErrorStatusReason.OK: 0>
        >>> ElegooErrorStatusReason.from_int(1)
        <ElegooErrorStatusReason.TEMP_ERROR: 1>

    """

    OK = 0
    TEMP_ERROR = 1
    FILAMENT_RUNOUT = 3
    FILAMENT_JAM = 6
    LEVEL_FAILED = 7
    UDISK_REMOVE = 12
    HOME_FAILED_X = 13
    HOME_FAILED_Z = 14
    HOME_FAILED = 17
    BED_ADHESION_FAILED = 18
    ERROR = 19
    MOVE_ABNORMAL = 20
    HOME_FAILED_Y = 23
    FILE_ERROR = 24
    CAMERA_ERROR = 25
    NETWORK_ERROR = 26
    SERVER_CONNECT_FAILED = 27
    DISCONNECT_APP = 28
    NOZZLE_TEMP_SENSOR_OFFLINE = 33
    BED_TEMP_SENSOR_OFFLINE = 34
    FILAMENT_ABOUT_TO_RUNOUT = 45

    @classmethod
    def from_int(cls, status_int: int) -> "ElegooErrorStatusReason | None":
        """
        Convert an integer to the corresponding ElegooErrorStatusReason enum member.

        Returns:
            The matching ElegooErrorStatusReason member if the integer is valid;
            otherwise, None.

        """
        try:
            return cls(status_int)
        except ValueError:
            return None


class ElegooFan(Enum):
    """
    Represents the different fan names in the Elegoo printer API.

    Attributes:
        MODEL_FAN: The fan that cools the model.
        AUXILIARY_FAN: The auxiliary fan.
        BOX_FAN: The fan that cools the enclosure.

    """

    MODEL_FAN = "ModelFan"
    AUXILIARY_FAN = "AuxiliaryFan"
    BOX_FAN = "BoxFan"

    @classmethod
    def from_key(cls, key: str) -> "ElegooFan | None":
        """
        Convert a key to the corresponding ElegooFan enum member.

        Returns:
            ElegooFan: The matching enum member if the key is valid, otherwise None.

        """
        pascal_case_string = key.replace("_", " ").title().replace(" ", "")
        for fan_name in cls:
            if fan_name.value == pascal_case_string:
                return fan_name
        return None


class PrinterType(Enum):
    """
    Represents the type of printer.

    Attributes:
        RESIN: A resin-based 3D printer.
        FDM: A fused deposition modeling (FDM) 3D printer.

    """

    RESIN = "resin"
    FDM = "fdm"

    @classmethod
    def from_model(cls, model: str | None) -> "PrinterType | None":
        """
        Return the printer type (RESIN or FDM) based on the provided model name.

        This method identifies printer types for all Elegoo printers that support
        the SDCP protocol (both WebSocket and MQTT variants).

        Supported Models:
            FDM Printers:
                - Centauri series (Centauri, Centauri Carbon)
                - Neptune series (Neptune 4, Neptune 4 Pro, Neptune 4 Plus,
                  Neptune 4 Max)

            Resin Printers:
                - Mars series (Mars 3, Mars 4, Mars 4 Ultra, Mars 5, Mars 5 Ultra)
                - Saturn series (Saturn 2, Saturn 3, Saturn 3 Ultra, Saturn 4,
                  Saturn 4 Ultra, Saturn 4 Ultra 16K)

        Arguments:
            model (str): The printer model name to evaluate.

        Returns:
            PrinterType or None: The corresponding printer type if the model matches a
            known FDM or resin printer, otherwise None.

        """
        if model is None:
            return None

        # FDM printer keywords - matches Centauri and Neptune series
        fdm_keywords = [
            "centauri",  # Matches: Centauri, Centauri Carbon
            "neptune",  # Matches: Neptune 4 series (all variants)
        ]

        # Resin printer keywords - matches Mars, Saturn and Jupiter series
        resin_keywords = [
            "mars",  # Matches: Mars 3, 4, 4 Ultra, 5, 5 Ultra
            "saturn",  # Matches: Saturn 2, 3, 3 Ultra, 4, 4 Ultra
            "jupiter",  # Matches: Jupiter 2021 (Chitu SDCP), Jupiter 2 (Elegoo5 HTTP)
        ]

        model_lower = model.lower()

        if any(keyword in model_lower for keyword in fdm_keywords):
            return cls.FDM

        if any(keyword in model_lower for keyword in resin_keywords):
            return cls.RESIN

        return None
