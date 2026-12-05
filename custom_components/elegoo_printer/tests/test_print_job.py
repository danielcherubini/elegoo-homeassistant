"""The print job the per-slot data belongs to: its layer, its end, its labels."""

from __future__ import annotations

from custom_components.elegoo_printer.gcode import (
    USAGE_PLANNED,
    USAGE_UNTIL_STOP,
    USAGE_WHOLE_PRINT,
    PrintJob,
)
from custom_components.elegoo_printer.sdcp.models.enums import ElegooPrintStatus
from custom_components.elegoo_printer.sdcp.models.printer import FileFilamentData


def test_the_highest_layer_is_kept_when_the_printer_resets_it_at_the_stop() -> None:
    job = PrintJob("task-1", "part.gcode")

    job.note_status(ElegooPrintStatus.PRINTING, 5)
    job.note_status(ElegooPrintStatus.PRINTING, 6)
    job.note_status(ElegooPrintStatus.STOPPED, 0)
    job.note_status(None, 0)

    assert job.result == "stopped"
    assert job.stopped_at_layer == 6


def test_nothing_changes_once_the_machine_is_idle() -> None:
    job = PrintJob("task-1", "part.gcode")

    job.note_status(ElegooPrintStatus.ERROR, 3)
    job.note_status(ElegooPrintStatus.STOPPED, 3, machine_idle=True)
    job.note_status(ElegooPrintStatus.LOADING, 9)

    assert job.ended
    assert job.result == "stopped"
    assert job.stopped_at_layer == 3


def test_a_print_resumed_after_an_error_ends_complete() -> None:
    """An opened cover stops the print as an error; resumed, it completes."""
    job = PrintJob("task-1", "part.gcode")

    job.note_status(ElegooPrintStatus.PRINTING, 40)
    job.note_status(ElegooPrintStatus.ERROR, 41)
    assert job.result == "error"
    job.note_status(ElegooPrintStatus.PRINTING, 41)
    assert job.result is None
    job.note_status(ElegooPrintStatus.PRINTING, 166)
    job.note_status(ElegooPrintStatus.COMPLETE, 166)
    job.note_status(ElegooPrintStatus.IDLE, 0, machine_idle=True)

    assert job.result == "complete"
    assert job.stopped_at_layer is None


def test_an_error_then_a_stop_ends_stopped_at_the_error_layer() -> None:
    job = PrintJob("task-1", "part.gcode")

    job.note_status(ElegooPrintStatus.PRINTING, 60)
    job.note_status(ElegooPrintStatus.ERROR, 61)
    job.note_status(ElegooPrintStatus.STOPPING, 61)
    job.note_status(ElegooPrintStatus.STOPPED, 0, machine_idle=True)

    assert job.result == "stopped"
    assert job.stopped_at_layer == 61


def test_an_idle_sub_status_while_printing_keeps_the_result() -> None:
    """The CC2 reports print status idle at its stop, before the machine idles."""
    job = PrintJob("task-1", "part.gcode")

    job.note_status(ElegooPrintStatus.STOPPED, 7)
    job.note_status(ElegooPrintStatus.IDLE, 0)

    assert job.result == "stopped"
    assert not job.ended


def test_a_completed_print_has_no_stop_layer() -> None:
    job = PrintJob("task-1", "part.gcode")

    job.note_status(ElegooPrintStatus.COMPLETE, 166)

    assert job.stopped_at_layer is None


def test_labels_say_what_the_figures_stand_for() -> None:
    job = PrintJob("task-1", "part.gcode")
    running = FileFilamentData()
    job.label(running)
    assert (running.task_id, running.print_result, running.usage) == (
        "task-1",
        None,
        None,
    )

    job.note_status(ElegooPrintStatus.STOPPED, 4)
    planned = FileFilamentData()
    replayed = FileFilamentData(measured_usage=USAGE_UNTIL_STOP)
    job.label(planned)
    job.label(replayed)
    assert planned.usage == USAGE_PLANNED
    assert replayed.usage == USAGE_UNTIL_STOP

    finished = PrintJob("task-2", "part.gcode")
    finished.note_status(ElegooPrintStatus.COMPLETE)
    whole = FileFilamentData()
    finished.label(whole)
    assert whole.usage == USAGE_WHOLE_PRINT


def test_a_job_named_while_idle_ignores_the_last_print_until_it_runs() -> None:
    """The printer can name the new job before it leaves idle."""
    job = PrintJob("task-2", "part.gcode")

    job.note_status(ElegooPrintStatus.COMPLETE, 166, machine_idle=True)
    assert not job.ended
    assert job.result is None
    assert job.last_layer == 0

    job.note_status(ElegooPrintStatus.PRINTING, 20)
    job.note_status(ElegooPrintStatus.STOPPED, 0)
    job.note_status(ElegooPrintStatus.IDLE, 0, machine_idle=True)

    assert job.ended
    assert job.result == "stopped"
    assert job.stopped_at_layer == 20


def test_relabelled_data_follows_a_resumed_error_to_complete() -> None:
    """Data fetched mid-print is labelled on every update, so the usage moves."""
    job = PrintJob("task-1", "part.gcode")
    data = FileFilamentData()

    job.note_status(ElegooPrintStatus.ERROR, 41)
    job.label(data)
    assert data.usage == USAGE_PLANNED
    job.note_status(ElegooPrintStatus.PRINTING, 42)
    job.label(data)
    assert data.usage is None
    job.note_status(ElegooPrintStatus.COMPLETE, 166)
    job.label(data)

    assert (data.print_result, data.usage) == ("complete", USAGE_WHOLE_PRINT)


def test_a_replayed_usage_is_kept_whatever_the_result() -> None:
    """A stop at or past the last layer replays as the whole print."""
    job = PrintJob("task-1", "part.gcode")
    data = FileFilamentData(measured_usage=USAGE_WHOLE_PRINT)

    job.note_status(ElegooPrintStatus.STOPPED, 166)
    job.label(data)

    assert (data.print_result, data.usage) == ("stopped", USAGE_WHOLE_PRINT)


def test_a_saved_job_comes_back_as_it_was() -> None:
    job = PrintJob("task-1", "part.gcode")
    job.note_status(ElegooPrintStatus.PRINTING, 5)
    job.note_status(ElegooPrintStatus.STOPPED, 0, machine_idle=True)

    restored = PrintJob.from_dict(job.to_dict())

    assert restored == job
    assert restored is not None
    assert not restored.restored


def test_a_job_saved_mid_print_is_marked_restored_until_seen_printing() -> None:
    """Its end, if it came while Home Assistant was down, is not known yet."""
    job = PrintJob("task-1", "part.gcode")
    job.note_status(ElegooPrintStatus.PRINTING, 5)

    restored = PrintJob.from_dict(job.to_dict())
    assert restored is not None
    assert restored.restored

    restored.note_status(ElegooPrintStatus.PRINTING, 6)
    assert not restored.restored
    assert restored.last_layer == 6


def test_a_job_restored_mid_print_stays_restored_when_found_idle() -> None:
    job = PrintJob("task-1", "part.gcode")
    job.note_status(ElegooPrintStatus.PRINTING, 5)
    restored = PrintJob.from_dict(job.to_dict())
    assert restored is not None

    restored.note_status(None, 0, machine_idle=True)

    assert restored.ended
    assert restored.restored


def test_a_broken_save_is_ignored() -> None:
    assert PrintJob.from_dict({}) is None
    assert (
        PrintJob.from_dict({"task_id": "t", "filename": "f", "last_layer": "a"}) is None
    )


def test_an_unknown_saved_result_is_dropped_and_the_job_kept() -> None:
    job = PrintJob.from_dict({"task_id": "t", "filename": "f", "result": "x"})

    assert job is not None
    assert job.result is None


def test_the_history_says_how_a_print_ended_while_away() -> None:
    job = PrintJob("task-1", "part.gcode")
    job.note_status(ElegooPrintStatus.PRINTING, 5)
    restored = PrintJob.from_dict(job.to_dict())
    assert restored is not None
    restored.note_status(None, 0, machine_idle=True)

    restored.apply_history("stopped", 40)

    assert not restored.restored
    assert restored.result == "stopped"
    assert restored.stopped_at_layer == 40


def test_an_unknown_history_leaves_the_job_as_it_was() -> None:
    job = PrintJob("task-1", "part.gcode")
    job.note_status(ElegooPrintStatus.PRINTING, 5)

    job.apply_history(None, 3)

    assert job.result is None
    assert job.last_layer == 5


def test_an_end_without_an_end_status_is_unseen() -> None:
    """Idle again straight from printing: the printer was out of reach."""
    job = PrintJob("task-1", "part.gcode")
    job.note_status(ElegooPrintStatus.PRINTING, 5)
    job.note_status(None, 0, machine_idle=True)

    assert job.end_unseen


def test_a_seen_end_is_not_unseen() -> None:
    job = PrintJob("task-1", "part.gcode")
    job.note_status(ElegooPrintStatus.PRINTING, 5)
    job.note_status(ElegooPrintStatus.COMPLETE, 5)
    job.note_status(None, 0, machine_idle=True)

    assert not job.end_unseen
