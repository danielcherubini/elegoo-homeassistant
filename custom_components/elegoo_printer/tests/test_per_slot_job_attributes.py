"""The A1-A4 grams sensors name the print job their data belongs to."""

from types import SimpleNamespace

from custom_components.elegoo_printer.definitions import (
    PRINTER_STATUS_GCODE_PROXY_FILAMENT,
)
from custom_components.elegoo_printer.sdcp.models.printer import (
    FileFilamentData,
    PrinterData,
)


def _grams_attributes(printer_data: PrinterData) -> dict:
    description = next(
        item for item in PRINTER_STATUS_GCODE_PROXY_FILAMENT if item.key == "a1_grams"
    )
    entity = SimpleNamespace(coordinator=SimpleNamespace(data=printer_data))
    return description.extra_attributes(entity)


def test_a_finished_print_is_named_with_its_result() -> None:
    printer_data = PrinterData()
    printer_data.gcode_filament_data = FileFilamentData(
        filename="part.gcode",
        per_slot_grams=[0.0, 3.15],
        task_id="task-1",
        print_result="complete",
        usage="whole_print",
    )

    assert _grams_attributes(printer_data) == {
        "task_id": "task-1",
        "filename": "part.gcode",
        "print_result": "complete",
        "usage": "whole_print",
    }


def test_a_stopped_print_shows_its_stop_layer_and_its_plan() -> None:
    printer_data = PrinterData()
    printer_data.gcode_filament_data = FileFilamentData(
        per_slot_grams=[1.2, 0.5],
        planned_per_slot_grams=[4.0, 3.0],
        task_id="task-1",
        print_result="stopped",
        usage="until_stop",
        stopped_at_layer=12,
    )

    attributes = _grams_attributes(printer_data)

    assert attributes["usage"] == "until_stop"
    assert attributes["stopped_at_layer"] == 12
    assert attributes["planned_grams"] == 4.0


def test_a_running_print_has_no_result_yet() -> None:
    printer_data = PrinterData()
    printer_data.gcode_filament_data = FileFilamentData(task_id="task-2")

    assert _grams_attributes(printer_data)["print_result"] is None


def test_no_data_means_no_attributes() -> None:
    assert _grams_attributes(PrinterData()) == {}


def test_the_grams_name_the_filament_they_belong_to() -> None:
    """
    The slicer's name for the filament, from the G-code, not the tray's spool.

    The grams follow the G-code's filament order, and a print can be sent to
    other trays, so the name sensor (the spool in the tray) may describe a
    different filament. The automation deducts by this name instead.
    """
    printer_data = PrinterData()
    printer_data.gcode_filament_data = FileFilamentData(
        per_slot_grams=[3.15, 0.0],
        filament_names=["ElegooPLA-Basic-Sky Blue", ""],
    )

    assert _grams_attributes(printer_data)["filament_name"] == (
        "ElegooPLA-Basic-Sky Blue"
    )


def test_an_unnamed_filament_has_no_name_attribute() -> None:
    printer_data = PrinterData()
    printer_data.gcode_filament_data = FileFilamentData(
        per_slot_grams=[0.0], filament_names=[""]
    )

    assert "filament_name" not in _grams_attributes(printer_data)
