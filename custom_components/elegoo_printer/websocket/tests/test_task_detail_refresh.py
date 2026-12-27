"""
Task detail must be re-fetched when the running task's print status changes.

SDCP FDM printers (Centauri Carbon) only report *why* a job paused or
failed in the task detail (Cmd 321 ``ErrorStatusReason``, e.g. 3 = filament
runout). The detail used to be fetched once per task and then served from
cache, so ``error_status_reason`` stayed ``ok`` through a runout pause.

The end-to-end test replays a real Centauri Carbon (fw 1.4.49) runout
captured on the wire: PrintInfo.Status 13 -> 5 -> 6 with ErrorStatusReason
45 in the Cmd 321 reply, then on resume 6 -> 16 -> 20 -> 13 with the
reason back to 0.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

from custom_components.elegoo_printer.sdcp.const import CMD_RETRIEVE_TASK_DETAILS
from custom_components.elegoo_printer.sdcp.models.enums import (
    ElegooErrorStatusReason,
    PrinterType,
)
from custom_components.elegoo_printer.sdcp.models.print_history_detail import (
    PrintHistoryDetail,
)

if TYPE_CHECKING:
    from custom_components.elegoo_printer.websocket.client import (
        ElegooPrinterClient,
    )

TASK_ID = "5a09943b-b387-4799-aa31-97d40a47fb34"
OTHER_TASK_ID = "11111111-2222-3333-4444-555555555555"

# FDM PrintInfo.Status wire codes (elegoo-link CC adapter table).
FDM_PRINTING = 13
FDM_PAUSING = 5
FDM_PAUSED = 6
FDM_PREHEATING = 16
FDM_PREHEATING_COMPLETED = 20

# Cmd 321 ErrorStatusReason codes.
REASON_OK = 0
REASON_RUNOUT_SENSOR = 45  # what a Centauri Carbon reports on a runout pause


def _status_frame(print_status: int, task_id: str = TASK_ID) -> dict[str, Any]:
    """Build a Centauri Carbon style ws status push (whole-frame shape)."""
    return {
        "Status": {
            "CurrentStatus": [1],
            "PrintInfo": {
                "Status": print_status,
                "CurrentLayer": 15,
                "TotalLayer": 91,
                "TaskId": task_id,
                "Filename": "part.gcode",
                "Progress": 24,
            },
        },
        "MainboardID": "test_mainboard_id_12345",
        "Topic": "sdcp/status/test_mainboard_id_12345",
    }


def _detail(task_id: str, reason: int) -> PrintHistoryDetail:
    return PrintHistoryDetail({"TaskId": task_id, "ErrorStatusReason": reason})


def _fdm(ws_client: ElegooPrinterClient) -> ElegooPrinterClient:
    ws_client.printer.printer_type = PrinterType.FDM
    return ws_client


def test_status_change_drops_cached_detail_for_running_task(
    ws_client: ElegooPrinterClient,
) -> None:
    """Printing -> pausing resets the cached entry (key kept, value None)."""
    client = _fdm(ws_client)
    client._status_handler(_status_frame(FDM_PRINTING))
    client.printer_data.print_history[TASK_ID] = _detail(TASK_ID, 0)

    client._status_handler(_status_frame(FDM_PAUSING))

    assert TASK_ID in client.printer_data.print_history
    assert client.printer_data.print_history[TASK_ID] is None


def test_unchanged_status_keeps_cached_detail(
    ws_client: ElegooPrinterClient,
) -> None:
    """Repeated pushes with the same print status do not trigger refetches."""
    client = _fdm(ws_client)
    client._status_handler(_status_frame(FDM_PRINTING))
    cached = _detail(TASK_ID, 0)
    client.printer_data.print_history[TASK_ID] = cached

    client._status_handler(_status_frame(FDM_PRINTING))

    assert client.printer_data.print_history[TASK_ID] is cached


def test_new_task_does_not_touch_previous_task_detail(
    ws_client: ElegooPrinterClient,
) -> None:
    """A different TaskId is a new job, not a status change of the old one."""
    client = _fdm(ws_client)
    client._status_handler(_status_frame(FDM_PRINTING, OTHER_TASK_ID))
    old = _detail(OTHER_TASK_ID, 0)
    client.printer_data.print_history[OTHER_TASK_ID] = old

    client._status_handler(_status_frame(FDM_PAUSED, TASK_ID))

    assert client.printer_data.print_history[OTHER_TASK_ID] is old
    assert TASK_ID not in client.printer_data.print_history


def test_first_status_after_connect_keeps_cache(
    ws_client: ElegooPrinterClient,
) -> None:
    """With no previous status for the task there is nothing to compare."""
    client = _fdm(ws_client)
    cached = _detail(TASK_ID, 0)
    client.printer_data.print_history[TASK_ID] = cached

    client._status_handler(_status_frame(FDM_PAUSED))

    assert client.printer_data.print_history[TASK_ID] is cached


async def test_runout_reason_reaches_current_task_after_pause(
    ws_client: ElegooPrinterClient,
) -> None:
    """
    Replay a captured Centauri Carbon runout; the reason clears on resume.

    Before the fix the detail cached at job start (reason 0) was served for
    the whole job, so the reason never left OK.
    """
    client = _fdm(ws_client)
    reason = {"value": REASON_OK}

    async def fake_send(cmd: int, data: dict[str, Any] | None = None) -> None:
        assert cmd == CMD_RETRIEVE_TASK_DETAILS
        assert data == {"Id": [TASK_ID]}
        client._print_history_detail_handler(
            {
                "HistoryDetailList": [
                    {"TaskId": TASK_ID, "ErrorStatusReason": reason["value"]}
                ]
            }
        )

    client._send_printer_cmd = AsyncMock(side_effect=fake_send)  # type: ignore[method-assign]

    async def push(print_status: int) -> ElegooErrorStatusReason | None:
        client._status_handler(_status_frame(print_status))
        task = await client.async_get_printer_current_task()
        assert task is not None
        return task.error_status_reason

    assert await push(FDM_PRINTING) is ElegooErrorStatusReason.OK
    # Steady printing: served from cache, no new request.
    assert await push(FDM_PRINTING) is ElegooErrorStatusReason.OK
    assert client._send_printer_cmd.await_count == 1

    # Filament end passes the runout sensor: the printer pauses.
    reason["value"] = REASON_RUNOUT_SENSOR
    about_to_runout = ElegooErrorStatusReason.FILAMENT_ABOUT_TO_RUNOUT
    assert await push(FDM_PAUSING) is about_to_runout
    assert await push(FDM_PAUSED) is about_to_runout
    assert client._send_printer_cmd.await_count == 3

    # New spool loaded, print resumed: the reason clears again.
    reason["value"] = REASON_OK
    assert await push(FDM_PREHEATING) is ElegooErrorStatusReason.OK
    assert await push(FDM_PREHEATING_COMPLETED) is ElegooErrorStatusReason.OK
    assert await push(FDM_PRINTING) is ElegooErrorStatusReason.OK


async def test_filament_runout_code_is_also_surfaced(
    ws_client: ElegooPrinterClient,
) -> None:
    """Code 3 (FILAMENT_RUNOUT) flows through the same refresh path."""
    client = _fdm(ws_client)
    reason = {"value": REASON_OK}

    async def fake_send(cmd: int, data: dict[str, Any] | None = None) -> None:  # noqa: ARG001
        client._print_history_detail_handler(
            {
                "HistoryDetailList": [
                    {"TaskId": TASK_ID, "ErrorStatusReason": reason["value"]}
                ]
            }
        )

    client._send_printer_cmd = AsyncMock(side_effect=fake_send)  # type: ignore[method-assign]
    client._status_handler(_status_frame(FDM_PRINTING))
    await client.async_get_printer_current_task()

    reason["value"] = 3
    client._status_handler(_status_frame(FDM_PAUSED))
    task = await client.async_get_printer_current_task()

    assert task is not None
    assert task.error_status_reason is ElegooErrorStatusReason.FILAMENT_RUNOUT
