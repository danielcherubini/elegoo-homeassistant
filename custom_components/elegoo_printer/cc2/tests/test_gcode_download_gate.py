"""
Tests for when the CC2 client reads a print's G-code from the printer.

The printer serves its files only while it is idle, and stops reporting the
job the moment it ends, so the client remembers the job it saw printing and
reads its file once the printer is idle. A CC2 download moves the whole file
(the printer ignores Range), so it runs one at a time, at most
DOWNLOAD_MAX_ATTEMPTS per job, DOWNLOAD_RETRY_SECONDS apart.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.elegoo_printer.cc2.client import ElegooCC2Client
from custom_components.elegoo_printer.cc2.const import (
    CC2_STATUS_IDLE,
    CC2_STATUS_PRINTING,
    CC2_SUBSTATUS_NONE,
    CC2_SUBSTATUS_PRINTING,
    CC2_SUBSTATUS_PRINTING_COMPLETED,
    CC2_SUBSTATUS_STOPPED,
)
from custom_components.elegoo_printer.gcode.download import (
    DOWNLOAD_MAX_ATTEMPTS,
    DOWNLOAD_RETRY_SECONDS,
    PrinterGCodeDownloader,
)
from custom_components.elegoo_printer.sdcp.models.printer import Printer

if TYPE_CHECKING:
    from collections.abc import Iterator

FILENAME = "CC2_part.gcode"
PAYLOAD: dict[str, Any] = {
    "filename": FILENAME,
    "slicer_version": "ElegooSlicer 1.5.3.5",
    "filament": {
        "per_slot_grams": [0.0, 3.15, 0.0, 0.0],
        "filament_names": ["PLA A", "PLA B", "PLA C", "PLA D"],
    },
}


class _FakeDownloader(PrinterGCodeDownloader):
    """Return ``payload``, after ``release`` is set when one is given."""

    def __init__(
        self, payload: dict[str, Any] | None, release: asyncio.Event | None = None
    ) -> None:
        """Record every fetch in ``calls``."""
        super().__init__("192.0.2.1", MagicMock(), port=0)
        self.payload = payload
        self.release = release
        self.calls: list[str] = []
        self.stop_layers: list[int | None] = []

    async def fetch_filament_data(
        self, filename: str, *, stopped_at_layer: int | None = None
    ) -> dict[str, Any] | None:
        self.stop_layers.append(stopped_at_layer)
        """Return the canned payload."""
        self.calls.append(filename)
        if self.release is not None:
            await self.release.wait()
        return self.payload


@pytest.fixture(autouse=True)
def _no_other_background_requests() -> Iterator[None]:
    """Stub out the file-detail and thumbnail requests of _update_current_job."""
    with (
        patch.object(ElegooCC2Client, "_request_file_detail_background"),
        patch.object(ElegooCC2Client, "_request_file_thumbnail_background"),
    ):
        yield


def _client(source: Any) -> ElegooCC2Client:
    """Build a CC2 client with the given per-slot filament source."""
    return ElegooCC2Client(
        printer_ip="192.0.2.1",
        serial_number="TESTSN",
        printer=Printer(),
        gcode_source=source,
    )


def _push(  # noqa: PLR0913 - keyword-only status fields
    client: ElegooCC2Client,
    *,
    task_id: str = "task-1",
    filename: str = FILENAME,
    machine_status: int = CC2_STATUS_PRINTING,
    sub_status: int = CC2_SUBSTATUS_PRINTING,
    current_layer: int = 0,
) -> None:
    """Apply a status push; an empty task_id means the printer reports no job."""
    print_status = (
        {
            "uuid": task_id,
            "filename": filename,
            "total_layer": 10,
            "current_layer": current_layer,
        }
        if task_id
        else {"uuid": "", "filename": "", "current_layer": 0}
    )
    client._cached_status = {
        "machine_status": {"status": machine_status, "sub_status": sub_status},
        "print_status": print_status,
    }
    client._update_printer_status()


def _finish(
    client: ElegooCC2Client,
    *,
    task_id: str = "task-1",
    filename: str = FILENAME,
    ended_as: int = CC2_SUBSTATUS_PRINTING_COMPLETED,
) -> None:
    """Print a job, end it, and go idle with no job reported, as the CC2 does."""
    _push(client, task_id=task_id, filename=filename)
    _push(client, task_id=task_id, filename=filename, sub_status=ended_as)
    _idle(client)


def _idle(client: ElegooCC2Client) -> None:
    """Push an idle status that reports no job."""
    _push(
        client,
        task_id="",
        machine_status=CC2_STATUS_IDLE,
        sub_status=CC2_SUBSTATUS_NONE,
    )


def _past_retry_window(client: ElegooCC2Client) -> None:
    client._gcode_download_attempt_at = time.monotonic() - DOWNLOAD_RETRY_SECONDS - 1


async def _settle(client: ElegooCC2Client) -> None:
    """Let every background task the client started finish."""
    await asyncio.gather(*client._background_tasks, return_exceptions=True)


class TestPrinterDownloadGate:
    """When the printer's copy of a job's G-code is read."""

    def test_a_stopped_print_is_read_up_to_the_layer_it_reached(self) -> None:
        """The printer reports layer 0 at the stop; the last layer printed counts."""

        async def run() -> None:
            downloader = _FakeDownloader(PAYLOAD)
            client = _client(downloader)

            for layer in (1, 5, 6):
                _push(client, current_layer=layer)
            _push(client, sub_status=CC2_SUBSTATUS_STOPPED, current_layer=0)
            _idle(client)
            await _settle(client)

            assert downloader.stop_layers == [6]

        asyncio.run(run())

    def test_a_completed_print_is_read_whole(self) -> None:
        """A complete print used its whole plan: no replay is asked for."""

        async def run() -> None:
            downloader = _FakeDownloader(PAYLOAD)
            client = _client(downloader)

            _push(client, current_layer=10)
            _finish(client)
            await _settle(client)

            assert downloader.stop_layers == [None]
            filament = client.printer_data.gcode_filament_data
            assert filament is not None
            assert filament.usage == "whole_print"

        asyncio.run(run())

    def test_not_read_while_printing(self) -> None:
        """The CC2 does not answer /download mid-print, so nothing is asked."""

        async def run() -> None:
            downloader = _FakeDownloader(PAYLOAD)
            client = _client(downloader)

            for _ in range(3):
                _push(client)
                await _settle(client)

            assert downloader.calls == []

        asyncio.run(run())

    def test_read_once_the_print_ends_and_kept_until_the_next(self) -> None:
        """The finished job's data stays on the sensors, with its id and result."""

        async def run() -> None:
            downloader = _FakeDownloader(PAYLOAD)
            client = _client(downloader)

            _finish(client)
            await _settle(client)
            for _ in range(3):
                _past_retry_window(client)
                _idle(client)
                await _settle(client)

            assert downloader.calls == [FILENAME]
            filament = client.printer_data.gcode_filament_data
            assert filament is not None
            assert filament.per_slot_grams == [0.0, 3.15, 0.0, 0.0]
            assert filament.task_id == "task-1"
            assert filament.print_result == "complete"

        asyncio.run(run())

    def test_a_stopped_print_carries_its_result(self) -> None:
        """A cancelled print's data is read too; its result says it stopped."""

        async def run() -> None:
            client = _client(_FakeDownloader(PAYLOAD))

            _finish(client, ended_as=CC2_SUBSTATUS_STOPPED)
            await _settle(client)
            _idle(client)

            filament = client.printer_data.gcode_filament_data
            assert filament is not None
            assert filament.print_result == "stopped"

        asyncio.run(run())

    def test_a_job_named_while_still_idle_is_read_after_it_prints(self) -> None:
        """The read waits for this job to print and end, not the last one's."""
        # The job can appear while the machine is still idle, with the last
        # print's layer and result.

        async def run() -> None:
            downloader = _FakeDownloader(PAYLOAD)
            client = _client(downloader)

            _push(
                client,
                machine_status=CC2_STATUS_IDLE,
                sub_status=CC2_SUBSTATUS_PRINTING_COMPLETED,
                current_layer=166,
            )
            await _settle(client)
            assert downloader.calls == []

            for layer in (1, 4):
                _push(client, current_layer=layer)
            _push(client, sub_status=CC2_SUBSTATUS_STOPPED, current_layer=0)
            _idle(client)
            await _settle(client)

            assert downloader.stop_layers == [4]
            filament = client.printer_data.gcode_filament_data
            assert filament is not None
            assert filament.print_result == "stopped"

        asyncio.run(run())

    def test_a_job_reported_while_idle_keeps_the_last_prints_data(self) -> None:
        """A rebooted printer can name a job without printing it."""

        async def run() -> None:
            downloader = _FakeDownloader(PAYLOAD)
            client = _client(downloader)

            _finish(client)
            await _settle(client)
            _idle(client)
            assert client.printer_data.gcode_filament_data is not None
            _push(
                client,
                task_id="task-2",
                filename="CC2_other.gcode",
                machine_status=CC2_STATUS_IDLE,
            )
            await _settle(client)

            filament = client.printer_data.gcode_filament_data
            assert filament is not None
            assert filament.task_id == "task-1"
            assert downloader.calls == [FILENAME]

        asyncio.run(run())

    def test_no_job_seen_printing_means_nothing_to_read(self) -> None:
        """An idle printer after an HA restart reports no job, so none is read."""

        async def run() -> None:
            downloader = _FakeDownloader(PAYLOAD)
            client = _client(downloader)

            _idle(client)
            await _settle(client)

            assert downloader.calls == []

        asyncio.run(run())

    def test_one_download_at_a_time(self) -> None:
        """Status pushes during a download do not start another one."""

        async def run() -> None:
            release = asyncio.Event()
            downloader = _FakeDownloader(PAYLOAD, release)
            client = _client(downloader)

            _finish(client)
            for _ in range(3):
                _past_retry_window(client)
                _idle(client)
                await asyncio.sleep(0)
            assert downloader.calls == [FILENAME]

            release.set()
            await _settle(client)

        asyncio.run(run())

    def test_attempts_are_spaced_and_capped(self) -> None:
        """A failing download is retried after the window, up to the cap."""

        async def run() -> None:
            downloader = _FakeDownloader(None)
            client = _client(downloader)

            _finish(client)
            await _settle(client)
            _idle(client)
            await _settle(client)
            assert len(downloader.calls) == 1

            for _ in range(DOWNLOAD_MAX_ATTEMPTS + 2):
                _past_retry_window(client)
                _idle(client)
                await _settle(client)
            assert len(downloader.calls) == DOWNLOAD_MAX_ATTEMPTS

        asyncio.run(run())

    def test_a_file_without_usage_lines_is_downloaded_once(self) -> None:
        """An empty dict means the file holds no per-slot data: no more tries."""

        async def run() -> None:
            downloader = _FakeDownloader({})
            client = _client(downloader)

            _finish(client)
            await _settle(client)
            for _ in range(DOWNLOAD_MAX_ATTEMPTS + 1):
                _past_retry_window(client)
                _idle(client)
                await _settle(client)

            assert downloader.calls == [FILENAME]

        asyncio.run(run())

    def test_a_new_job_cancels_the_previous_download(self) -> None:
        """A download still running for the previous job is cancelled."""

        async def run() -> None:
            downloader = _FakeDownloader(PAYLOAD, asyncio.Event())
            client = _client(downloader)

            _finish(client)
            await asyncio.sleep(0)
            first = client._gcode_download_task
            assert first is not None

            _push(client, task_id="task-2", filename="other.gcode")
            await _settle(client)

            assert first.cancelled()

        asyncio.run(run())

    def test_a_result_for_a_previous_job_is_not_cached(self) -> None:
        """A download that ends after a newer job started is dropped."""

        async def run() -> None:
            release = asyncio.Event()
            client = _client(_FakeDownloader(PAYLOAD, release))

            _finish(client)
            await asyncio.sleep(0)
            # The task is replaced before it can finish
            task = client._gcode_download_task
            client._gcode_download_task = None
            _push(client, task_id="task-2", filename="other.gcode")
            release.set()
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)

            details = client._integration_data.get("_file_details", {})
            assert "proxy_filament" not in details.get(FILENAME, {})

        asyncio.run(run())

    def test_a_reprint_of_the_same_file_reads_it_again(self) -> None:
        """'Print again' is a new task id: its data is read when it ends."""

        async def run() -> None:
            downloader = _FakeDownloader(PAYLOAD)
            client = _client(downloader)

            _finish(client, task_id="task-1")
            await _settle(client)
            _push(client, task_id="task-2")
            filament = client.printer_data.gcode_filament_data
            assert filament is None or not filament.per_slot_grams

            _finish(client, task_id="task-2")
            await _settle(client)
            _idle(client)

            assert downloader.calls == [FILENAME, FILENAME]
            filament = client.printer_data.gcode_filament_data
            assert filament is not None
            assert filament.task_id == "task-2"

        asyncio.run(run())

    def test_disconnect_cancels_a_running_download(self) -> None:
        """A reload stops the old client's download instead of leaving it running."""

        async def run() -> None:
            client = _client(_FakeDownloader(PAYLOAD, asyncio.Event()))

            _finish(client)
            await asyncio.sleep(0)
            task = client._gcode_download_task
            assert task is not None
            assert not task.done()

            await client.disconnect()

            assert task.cancelled()
            assert client._gcode_download_task is None

        asyncio.run(run())


class TestProxyRequests:
    """The proxy is asked on every status push until it has data."""

    def test_proxy_is_asked_on_every_status_push_until_it_has_data(self) -> None:
        """No download gate applies to the proxy."""
        client = _client(MagicMock())

        with patch.object(
            ElegooCC2Client, "_request_proxy_filament_background"
        ) as request_proxy_filament:
            for _ in range(3):
                _push(client)

        assert request_proxy_filament.call_count == 3  # noqa: PLR2004


def _history(*tasks: tuple[str, int]) -> AsyncMock:
    """Reply to a task list request (1036) with each (task id, task status)."""
    return AsyncMock(
        return_value={
            "id": 1,
            "result": {
                "history_task_list": [
                    {"task_id": task_id, "task_status": status}
                    for task_id, status in tasks
                ]
            },
        }
    )


def _saved_mid_print(layer: int) -> dict[str, Any]:
    """Return what a client saves once it saw the job print up to ``layer``."""
    client = _client(_FakeDownloader(PAYLOAD))
    for current in range(1, layer + 1):
        _push(client, current_layer=current)
    state = client.gcode_job_state()
    assert state is not None
    return state


class TestJobKeptAcrossRestarts:
    """The job and its data, saved and picked up again after a restart."""

    def test_a_read_job_comes_back_with_its_data(self) -> None:
        """The last print's data stays on the sensors after a restart."""

        async def run() -> None:
            before = _client(_FakeDownloader(PAYLOAD))
            _finish(before)
            await _settle(before)
            state = before.gcode_job_state()

            downloader = _FakeDownloader(PAYLOAD)
            after = _client(downloader)
            after.restore_gcode_job(state)
            _idle(after)
            await _settle(after)

            assert downloader.calls == []
            filament = after.printer_data.gcode_filament_data
            assert filament is not None
            assert filament.per_slot_grams == [0.0, 3.15, 0.0, 0.0]
            assert filament.task_id == "task-1"
            assert filament.print_result == "complete"

        asyncio.run(run())

    def test_the_data_survives_the_job_still_being_reported_while_idle(self) -> None:
        """The CC2 can name the last job after a reboot; its data is kept."""

        async def run() -> None:
            before = _client(_FakeDownloader(PAYLOAD))
            _finish(before)
            await _settle(before)

            downloader = _FakeDownloader(PAYLOAD)
            after = _client(downloader)
            after.restore_gcode_job(before.gcode_job_state())
            _push(after, machine_status=CC2_STATUS_IDLE, sub_status=CC2_SUBSTATUS_NONE)
            await _settle(after)

            assert downloader.calls == []
            assert after.printer_data.gcode_filament_data is not None

        asyncio.run(run())

    def test_a_print_stopped_while_away_is_read_from_the_history(self) -> None:
        """It is read up to the last layer seen, as the history says it stopped."""

        async def run() -> None:
            downloader = _FakeDownloader(PAYLOAD)
            after = _client(downloader)
            after.restore_gcode_job(_saved_mid_print(12))
            with patch.object(after, "_send_command", _history(("task-1", 2))):
                _idle(after)
                await _settle(after)

            assert downloader.stop_layers == [12]
            filament = after.printer_data.gcode_filament_data
            assert filament is not None
            assert filament.print_result == "stopped"

        asyncio.run(run())

    def test_a_print_completed_while_away_is_read_whole(self) -> None:
        """No replay is asked for a print the history says completed."""

        async def run() -> None:
            downloader = _FakeDownloader(PAYLOAD)
            after = _client(downloader)
            after.restore_gcode_job(_saved_mid_print(12))
            with patch.object(after, "_send_command", _history(("task-1", 1))):
                _idle(after)
                await _settle(after)

            assert downloader.stop_layers == [None]
            filament = after.printer_data.gcode_filament_data
            assert filament is not None
            assert filament.print_result == "complete"
            assert filament.usage == "whole_print"

        asyncio.run(run())

    def test_a_print_still_running_is_followed_on(self) -> None:
        """No history is asked: the end is seen as usual."""

        async def run() -> None:
            downloader = _FakeDownloader(PAYLOAD)
            after = _client(downloader)
            after.restore_gcode_job(_saved_mid_print(12))
            history = _history()
            with patch.object(after, "_send_command", history):
                _push(after, current_layer=13)
                _push(after, sub_status=CC2_SUBSTATUS_STOPPED, current_layer=0)
                _idle(after)
                await _settle(after)

            history.assert_not_awaited()
            assert downloader.stop_layers == [13]

        asyncio.run(run())

    def test_every_change_is_handed_on_to_be_saved(self) -> None:
        """The job is saved from its start, and again with its data at the end."""

        async def run() -> None:
            client = _client(_FakeDownloader(PAYLOAD))
            saved: list[dict[str, Any]] = []
            client.on_gcode_job_change = saved.append

            _finish(client)
            await _settle(client)

            assert saved[0]["job"]["started"]
            assert saved[-1]["job"]["ended"]
            assert saved[-1]["payload"] == PAYLOAD

        asyncio.run(run())

    def test_nothing_is_saved_for_the_proxy(self) -> None:
        """The proxy is asked again after a restart: there is nothing to keep."""
        client = _client(MagicMock())
        client._note_gcode_job("task-1", FILENAME)

        assert client.gcode_job_state() is None


class TestEndNotSeen:
    """A print that ended while the printer was out of reach."""

    def test_a_print_completed_while_out_of_reach_is_read_whole(self) -> None:
        """
        No end status was seen, only idle again: the history says it completed.

        Without the history it would be replayed up to the last layer seen
        before the printer dropped off, and undercount.
        """

        async def run() -> None:
            downloader = _FakeDownloader(PAYLOAD)
            client = _client(downloader)
            _push(client, current_layer=12)
            with patch.object(client, "_send_command", _history(("task-1", 1))):
                _idle(client)
                await _settle(client)

            assert downloader.stop_layers == [None]
            filament = client.printer_data.gcode_filament_data
            assert filament is not None
            assert filament.usage == "whole_print"

        asyncio.run(run())

    def test_a_seen_end_needs_no_history(self) -> None:
        """A print whose end status was seen asks no history."""

        async def run() -> None:
            client = _client(_FakeDownloader(PAYLOAD))
            history = _history()
            with patch.object(client, "_send_command", history):
                _finish(client)
                await _settle(client)

            history.assert_not_awaited()

        asyncio.run(run())

    def test_a_dropped_connection_then_idle_is_settled_by_the_history(self) -> None:
        """Seen printing, connection lost, back with the printer idle."""

        async def run() -> None:
            downloader = _FakeDownloader(PAYLOAD)
            client = _client(downloader)
            _push(client, current_layer=12)
            await client.disconnect()
            with patch.object(client, "_send_command", _history(("task-1", 1))):
                _idle(client)
                await _settle(client)

            assert downloader.stop_layers == [None]
            filament = client.printer_data.gcode_filament_data
            assert filament is not None
            assert filament.usage == "whole_print"

        asyncio.run(run())

    def test_an_unknown_history_status_is_logged_and_deducts_nothing(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A task status that is not an end is not guessed at."""

        async def run() -> None:
            client = _client(_FakeDownloader(PAYLOAD))
            _push(client, current_layer=12)
            with patch.object(client, "_send_command", _history(("task-1", 0))):
                _idle(client)
                await _settle(client)

            filament = client.printer_data.gcode_filament_data
            assert filament is not None
            assert filament.print_result is None

        asyncio.run(run())
        assert "task status 0 for task-1" in caplog.text

    @pytest.mark.parametrize("status", [2, 3])
    def test_either_cancel_status_is_read_up_to_the_last_layer(
        self, status: int
    ) -> None:
        """Elegoo labels both 2 and 3 "Cancel": a print that did not complete."""

        async def run() -> None:
            downloader = _FakeDownloader(PAYLOAD)
            client = _client(downloader)
            _push(client, current_layer=12)
            with patch.object(client, "_send_command", _history(("task-1", status))):
                _idle(client)
                await _settle(client)

            assert downloader.stop_layers == [12]
            filament = client.printer_data.gcode_filament_data
            assert filament is not None
            assert filament.print_result == "stopped"

        asyncio.run(run())
