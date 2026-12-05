"""
Per-slot filament data from G-code, for the A1-A4 sensors.

The data comes from one source per printer: the elegoo-printer-proxy REST API
when a GCode proxy URL is configured, otherwise the G-code the printer itself
serves back, parsed here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from custom_components.elegoo_printer.const import (
    CONF_GCODE_PRINTER_DOWNLOAD,
    DEFAULT_GCODE_PRINTER_DOWNLOAD,
)
from custom_components.elegoo_printer.sdcp.models.enums import (
    ElegooPrintStatus,
    PrinterType,
    ProtocolVersion,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from custom_components.elegoo_printer.sdcp.models.printer import (
        FileFilamentData,
        Printer,
    )

# Protocols whose printers serve their files back over HTTP: the Centauri
# Carbon 2 (/download) and SDCP-over-WebSocket printers (/local/).
_DOWNLOAD_PROTOCOLS = (ProtocolVersion.CC2, ProtocolVersion.V3)

# How a print ended, as the ``print_result`` the per-slot sensors carry. A
# Spoolman automation deducts only a "complete" print.
_PRINT_RESULTS = {
    ElegooPrintStatus.COMPLETE: "complete",
    ElegooPrintStatus.STOPPED: "stopped",
    ElegooPrintStatus.ERROR: "error",
}
# Print statuses that do not mean the print is running again after an end
# status: the CC2 also reports "idle" as a sub-status while a print prepares.
_NOT_RUNNING = (None, ElegooPrintStatus.IDLE, ElegooPrintStatus.UNRECOGNIZED)


# What the per-slot figures of an ended print stand for, as the ``usage`` the
# per-slot sensors carry: the whole print (it completed), what was used up to
# the layer it stopped at (replayed from its G-code), or the slicer's plan for
# the whole print (it stopped and no replay was possible).
USAGE_WHOLE_PRINT = "whole_print"
USAGE_UNTIL_STOP = "until_stop"
USAGE_PLANNED = "planned"


@dataclass
class PrintJob:
    """
    The print job the per-slot filament data belongs to.

    Both printers stop reporting a job's task id and file name the moment it
    ends, and serve the file only once they are idle, so the clients keep the
    job they saw printing and read its file after it ends.
    """

    task_id: str
    filename: str
    # "complete", "stopped" or "error" once the print has ended
    result: str | None = None
    # The highest layer the printer reported while printing
    last_layer: int = 0
    # The machine has been seen busy with this job
    started: bool = False
    # The printer is idle again: the job is over and nothing above changes
    ended: bool = False
    # Restored after a Home Assistant restart while it was printing: if it
    # ended while Home Assistant was down, how it ended is looked up in the
    # printer's print history before its file is read
    restored: bool = field(default=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        """Return the job as saved, to pick it up again after a restart."""
        return {
            "task_id": self.task_id,
            "filename": self.filename,
            "result": self.result,
            "last_layer": self.last_layer,
            "started": self.started,
            "ended": self.ended,
        }

    @classmethod
    def from_dict(cls, saved: Mapping[str, Any]) -> PrintJob | None:
        """Pick up a saved job; None if the record is not one."""
        try:
            job = cls(
                task_id=str(saved["task_id"]),
                filename=str(saved["filename"]),
                result=saved.get("result"),
                last_layer=int(saved.get("last_layer") or 0),
                started=bool(saved.get("started")),
                ended=bool(saved.get("ended")),
            )
        except (KeyError, TypeError, ValueError):
            return None
        if job.result not in _PRINT_RESULTS.values():
            job.result = None
        job.restored = job.started and not job.ended
        return job

    def apply_history(self, result: str | None, layer: int | None = None) -> None:
        """
        Take how a print that ended unseen ended, from the print history.

        Arguments:
            result: "complete", "stopped" or "error"; None if the history
                does not say, which leaves what was last seen.
            layer: The layer the print reached, when the history has it.

        """
        self.restored = False
        if result in _PRINT_RESULTS.values():
            self.result = result
        if layer and layer > self.last_layer:
            self.last_layer = layer

    def note_status(
        self,
        status: ElegooPrintStatus | None,
        layer: int | None = None,
        *,
        machine_idle: bool = False,
    ) -> None:
        """
        Follow the print: the layer it has reached, and how it ended.

        The latest end status counts, and a print that runs again clears it:
        an error such as an opened cover can be resumed, and the print then
        ends as complete. Both are fixed once the machine is idle. The layer
        is kept as the highest seen, because the printers report layer 0 as
        soon as a print stops.

        Until the machine is seen busy the job has not begun: the printer can
        name a new job while still idle, with the last print's status and
        layer, and none of that is this job's.
        """
        if self.ended or (machine_idle and not self.started):
            return
        self.started = True
        if not machine_idle:
            # Seen printing since the restart: it is followed as usual.
            self.restored = False
        if layer and layer > self.last_layer:
            self.last_layer = layer
        if status in _PRINT_RESULTS:
            self.result = _PRINT_RESULTS[status]
        elif status not in _NOT_RUNNING:
            self.result = None
        self.ended = machine_idle

    @property
    def end_unseen(self) -> bool:
        """
        Whether the print ended without its end being seen.

        It ended while Home Assistant was down (a job picked up after a
        restart), or while the printer was out of reach: it went idle with no
        completed or stopped status in between. Its result is then unknown
        until the printer's print history says.
        """
        return self.restored or (self.ended and self.result is None)

    @property
    def stopped_at_layer(self) -> int | None:
        """The last layer of a print that did not complete; None if it did."""
        return None if self.result == "complete" else self.last_layer

    def label(self, data: FileFilamentData) -> None:
        """
        Tie per-slot data to this job, and say what its figures stand for.

        The data can be labelled again as the job goes on (an error that is
        resumed, then a complete print), so the usage follows the latest
        result, unless the source already measured it from the file.
        """
        data.task_id = self.task_id
        data.print_result = self.result
        if data.measured_usage is not None:
            data.usage = data.measured_usage
        elif self.result is None:
            data.usage = None
        elif self.result == "complete":
            data.usage = USAGE_WHOLE_PRINT
        else:
            data.usage = USAGE_PLANNED


class GCodeFilamentSource(Protocol):
    """Where a printer's per-slot filament data comes from."""

    async def fetch_filament_data(
        self, filename: str, *, stopped_at_layer: int | None = None
    ) -> dict[str, Any] | None:
        """
        Return filament data for the file being printed.

        The payload has the shape of the proxy's ``GET /api/filament`` response:
        ``filename``, ``slicer_version`` and a ``filament`` object. None means no
        data yet, so asking again later may help. An empty dict means the file
        was read and holds no per-slot data, so asking again will not.

        Arguments:
            filename: The file name the printer reports for the current print.
            stopped_at_layer: For a print that stopped before the end, the last
                layer it reached; a source that can replay the file returns what
                was used by then.

        """
        ...


def printer_download_supported(printer: Printer) -> bool:
    """
    Whether this printer can serve its G-code back for the per-slot sensors.

    Only FDM printers on a protocol with a file download qualify. A printer
    whose type was never recorded does not, so the option is not offered for
    it and no download is attempted.
    """
    return (
        printer.printer_type == PrinterType.FDM
        and printer.protocol_version in _DOWNLOAD_PROTOCOLS
    )


def printer_download_enabled(printer: Printer, config: Mapping[str, Any]) -> bool:
    """
    Whether per-slot filament data is read from this printer's own G-code.

    True for printers that serve their files back, unless the option is off.
    The option defaults to on, so an entry without it uses the download. A
    GCode proxy URL, when set, takes priority and is the only source.
    """
    if not printer_download_supported(printer):
        return False
    return bool(config.get(CONF_GCODE_PRINTER_DOWNLOAD, DEFAULT_GCODE_PRINTER_DOWNLOAD))
