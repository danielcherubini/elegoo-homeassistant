"""Tests for CC1 per-slot filament fetching from the gcode proxy or the printer."""

import asyncio
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.elegoo_printer.gcode.download import (
    DOWNLOAD_MAX_ATTEMPTS,
    PrinterGCodeDownloader,
)
from custom_components.elegoo_printer.sdcp.models.enums import (
    ElegooMachineStatus,
    ElegooPrintStatus,
)
from custom_components.elegoo_printer.sdcp.models.printer import FileFilamentData
from custom_components.elegoo_printer.websocket.client import ElegooPrinterClient

PROXY_PAYLOAD: dict[str, Any] = {
    "filename": "CC1_benchy.gcode",
    "slicer_version": "ElegooSlicer 1.3.2.9",
    "filament": {
        "per_slot_mm": [0.0, 0.0, 0.0, 500.5],
        "per_slot_cm3": [0.0, 0.0, 0.0, 1.1],
        "per_slot_grams": [0.0, 0.0, 0.0, 1.4],
        "per_slot_cost": [0.0, 0.0, 0.0, 0.05],
        "per_slot_density": [0.0, 0.0, 0.0, 1.24],
        "per_slot_diameter": [0.0, 0.0, 0.0, 1.75],
        "filament_names": ["", "", "", "ElegooPLA-Basic-White"],
        "total_grams": 1.4,
        "total_cost": 0.05,
        "total_filament_changes": 0,
        "estimated_time": "1h 18m 10s",
    },
}


class _FakeGcodeProxy:
    """Stub proxy client returning a canned payload."""

    def __init__(self, payload: dict[str, Any] | None) -> None:
        self.payload = payload
        self.calls: list[str] = []
        self.stop_layers: list[int | None] = []

    async def fetch_filament_data(
        self, filename: str, *, stopped_at_layer: int | None = None
    ) -> dict[str, Any] | None:
        self.stop_layers.append(stopped_at_layer)
        self.calls.append(filename)
        return self.payload


def _make_client(proxy: _FakeGcodeProxy | None) -> ElegooPrinterClient:
    return ElegooPrinterClient(
        "192.168.1.50",
        session=MagicMock(),
        gcode_source=proxy,  # type: ignore[arg-type]
    )


def test_from_proxy_payload_maps_slots() -> None:
    """Proxy payload maps onto FileFilamentData per-slot fields."""
    data = FileFilamentData.from_proxy_payload(PROXY_PAYLOAD)
    assert data is not None
    assert data.per_slot_grams == [0.0, 0.0, 0.0, 1.4]
    assert data.filament_names[3] == "ElegooPLA-Basic-White"
    assert data.total_filament_used == 1.4
    assert data.filename == "CC1_benchy.gcode"
    assert data.slicer_version == "ElegooSlicer 1.3.2.9"


def test_from_proxy_payload_empty_returns_none() -> None:
    """A payload with no filament block yields None."""
    assert FileFilamentData.from_proxy_payload({"filename": "x.gcode"}) is None


def test_fetch_populates_printer_data() -> None:
    """A new print job triggers one proxy fetch and caches the result."""

    async def run() -> None:
        proxy = _FakeGcodeProxy(PROXY_PAYLOAD)
        client = _make_client(proxy)

        client._maybe_fetch_gcode_filament("CC1_benchy.gcode", "task-1")
        await asyncio.gather(*client._background_tasks)

        data = client.printer_data.gcode_filament_data
        assert data is not None
        assert data.per_slot_grams == [0.0, 0.0, 0.0, 1.4]
        assert proxy.calls == ["CC1_benchy.gcode"]

        # Repeated status pushes for the same job don't refetch
        client._maybe_fetch_gcode_filament("CC1_benchy.gcode", "task-1")
        await asyncio.gather(*client._background_tasks)
        assert proxy.calls == ["CC1_benchy.gcode"]

    asyncio.run(run())


def test_same_filename_new_task_refetches() -> None:
    """
    Re-printing the same filename as a new job refetches proxy data.

    Covers the multi-plate workflow: the same project file is re-sliced per
    plate and uploaded under an identical filename, so the job id is the
    only signal that the content changed.
    """

    async def run() -> None:
        proxy = _FakeGcodeProxy(PROXY_PAYLOAD)
        client = _make_client(proxy)

        client._maybe_fetch_gcode_filament("project.gcode", "task-1")
        await asyncio.gather(*client._background_tasks)
        assert proxy.calls == ["project.gcode"]

        # Same filename, new task — plate 2 of the same project
        client._maybe_fetch_gcode_filament("project.gcode", "task-2")
        # Previous job's data is dropped before the refetch lands
        await asyncio.gather(*client._background_tasks)
        assert proxy.calls == ["project.gcode", "project.gcode"]
        assert client.printer_data.gcode_filament_data is not None

    asyncio.run(run())


def test_new_filename_clears_previous_data() -> None:
    """A new print drops the previous print's filament data before fetching."""

    async def run() -> None:
        proxy = _FakeGcodeProxy(PROXY_PAYLOAD)
        client = _make_client(proxy)

        client._maybe_fetch_gcode_filament("first.gcode", "task-1")
        await asyncio.gather(*client._background_tasks)
        assert client.printer_data.gcode_filament_data is not None

        proxy.payload = None  # second file unknown to the proxy
        client._maybe_fetch_gcode_filament("second.gcode", "task-2")
        assert client.printer_data.gcode_filament_data is None
        await asyncio.gather(*client._background_tasks)
        assert client.printer_data.gcode_filament_data is None
        assert proxy.calls == ["first.gcode", "second.gcode"]

    asyncio.run(run())


def test_failed_fetch_does_not_mark_fetched() -> None:
    """A proxy miss leaves the job eligible for retry after the window."""

    async def run() -> None:
        proxy = _FakeGcodeProxy(None)
        client = _make_client(proxy)

        client._maybe_fetch_gcode_filament("missing.gcode", "task-1")
        await asyncio.gather(*client._background_tasks)

        assert client.printer_data.gcode_filament_data is None
        assert not client._gcode_job_done
        # Within the retry window the same job is not re-queried
        client._maybe_fetch_gcode_filament("missing.gcode", "task-1")
        assert proxy.calls == ["missing.gcode"]
        # After the window expires it retries
        client._gcode_filament_attempt_at = time.monotonic() - 120
        client._maybe_fetch_gcode_filament("missing.gcode", "task-1")
        await asyncio.gather(*client._background_tasks)
        assert proxy.calls == ["missing.gcode", "missing.gcode"]

    asyncio.run(run())


def test_pathed_filename_is_passed_to_the_source() -> None:
    """
    The storage path from SDCP status goes to the source as reported.

    The printer download needs the full path; the proxy client reduces it to
    the bare upload name itself.
    """

    async def run() -> None:
        proxy = _FakeGcodeProxy(PROXY_PAYLOAD)
        client = _make_client(proxy)

        client._maybe_fetch_gcode_filament("/local/deep_part.gcode", "task-1")
        await asyncio.gather(*client._background_tasks)

        assert proxy.calls == ["/local/deep_part.gcode"]
        assert client.printer_data.gcode_filament_data is not None

    asyncio.run(run())


class _FakeDownloader(PrinterGCodeDownloader):
    """A printer downloader that returns a canned payload."""

    def __init__(self, payload: dict[str, Any] | None) -> None:
        super().__init__("192.0.2.1", MagicMock(), port=0)
        self.payload = payload
        self.calls: list[str] = []
        self.stop_layers: list[int | None] = []

    async def fetch_filament_data(
        self, filename: str, *, stopped_at_layer: int | None = None
    ) -> dict[str, Any] | None:
        self.stop_layers.append(stopped_at_layer)
        self.calls.append(filename)
        return self.payload


def _printing(client: ElegooPrinterClient) -> ElegooPrinterClient:
    """Report the printer as printing."""
    client.printer_data.status.current_status = ElegooMachineStatus.PRINTING
    return client


def _ended(
    client: ElegooPrinterClient,
    filename: str = "/local/missing.gcode",
    task_id: str = "task-1",
) -> None:
    """
    Print a job, then end it: complete and idle, the job no longer reported.

    The printer serves its files only once it is idle, so a printer download
    starts here.
    """
    _printing(client)
    client._maybe_fetch_gcode_filament(filename, task_id)
    client.printer_data.status.print_info.status = ElegooPrintStatus.COMPLETE
    client.printer_data.status.current_status = ElegooMachineStatus.IDLE
    client._maybe_fetch_gcode_filament(None, None)


async def _retry_until_settled(client: ElegooPrinterClient, tries: int) -> None:
    """Re-run the hook ``tries`` times, each after the last fetch, past the window."""
    for _ in range(tries):
        await asyncio.gather(*client._background_tasks)
        client._gcode_filament_attempt_at = time.monotonic() - 120
        client._maybe_fetch_gcode_filament(None, None)


def test_a_stopped_print_is_read_up_to_the_layer_it_reached() -> None:
    """The last layer seen while printing goes with the download."""

    async def run() -> None:
        downloader = _FakeDownloader(PROXY_PAYLOAD)
        client = _make_client(downloader)  # type: ignore[arg-type]
        print_info = client.printer_data.status.print_info

        _printing(client)
        for layer in (3, 4):
            print_info.current_layer = layer
            client._maybe_fetch_gcode_filament("/local/part.gcode", "task-1")
        print_info.status = ElegooPrintStatus.STOPPED
        print_info.current_layer = 0
        client.printer_data.status.current_status = ElegooMachineStatus.IDLE
        client._maybe_fetch_gcode_filament(None, None)
        await asyncio.gather(*client._background_tasks)

        assert downloader.stop_layers == [4]
        filament = client.printer_data.gcode_filament_data
        assert filament is not None
        assert filament.print_result == "stopped"

    asyncio.run(run())


def test_printer_download_stops_after_max_attempts() -> None:
    """A printer download that keeps failing is tried DOWNLOAD_MAX_ATTEMPTS times."""

    async def run() -> None:
        downloader = _FakeDownloader(None)
        client = _make_client(downloader)  # type: ignore[arg-type]

        _ended(client)
        await _retry_until_settled(client, tries=5)
        await asyncio.gather(*client._background_tasks)

        assert downloader.calls == ["/local/missing.gcode"] * DOWNLOAD_MAX_ATTEMPTS

        # A new job gets its own attempts
        _ended(client, task_id="task-2")
        await asyncio.gather(*client._background_tasks)
        assert len(downloader.calls) == DOWNLOAD_MAX_ATTEMPTS + 1

    asyncio.run(run())


def test_proxy_retries_are_not_capped() -> None:
    """The proxy has no attempt cap: one try per retry window."""

    async def run() -> None:
        proxy = _FakeGcodeProxy(None)
        client = _make_client(proxy)

        for _ in range(6):
            await asyncio.gather(*client._background_tasks)
            client._gcode_filament_attempt_at = time.monotonic() - 120
            client._maybe_fetch_gcode_filament("/local/missing.gcode", "task-1")
        await asyncio.gather(*client._background_tasks)

        assert len(proxy.calls) == 6

    asyncio.run(run())


def test_late_result_for_a_superseded_job_is_dropped() -> None:
    """Data that arrives after a newer job started does not replace its data."""

    async def run() -> None:
        release_first = asyncio.Event()
        second_payload = {**PROXY_PAYLOAD, "filename": "second.gcode"}

        class _SlowThenFast(_FakeGcodeProxy):
            async def fetch_filament_data(
                self, filename: str, *, stopped_at_layer: int | None = None
            ) -> dict[str, Any] | None:
                self.stop_layers.append(stopped_at_layer)
                self.calls.append(filename)
                if filename == "first.gcode":
                    await release_first.wait()
                    return PROXY_PAYLOAD
                return second_payload

        source = _SlowThenFast(None)
        client = _make_client(source)

        client._maybe_fetch_gcode_filament("first.gcode", "task-1")
        await asyncio.sleep(0)
        client._maybe_fetch_gcode_filament("second.gcode", "task-2")
        await asyncio.sleep(0)
        release_first.set()
        # The first job's fetch is cancelled when the second job starts.
        await asyncio.gather(*client._background_tasks, return_exceptions=True)

        data = client.printer_data.gcode_filament_data
        assert data is not None
        assert data.filename == "second.gcode"
        assert client._gcode_job is not None
        assert client._gcode_job.task_id == "task-2"

    asyncio.run(run())


def test_no_proxy_or_no_task_is_noop() -> None:
    """Without a proxy client or an active job the hook does nothing."""
    client = _make_client(None)
    client._maybe_fetch_gcode_filament("anything.gcode", "task-1")
    assert not client._background_tasks

    proxy = _FakeGcodeProxy(PROXY_PAYLOAD)
    client = _make_client(proxy)
    client._maybe_fetch_gcode_filament("anything.gcode", None)
    client._maybe_fetch_gcode_filament(None, "task-1")
    assert not client._background_tasks
    assert client.printer_data.gcode_filament_data is None


class _SlowDownloader(_FakeDownloader):
    """A printer download that waits for ``release`` before it answers."""

    def __init__(self, payload: dict[str, Any] | None) -> None:
        super().__init__(payload)
        self.release = asyncio.Event()

    async def fetch_filament_data(
        self, filename: str, *, stopped_at_layer: int | None = None
    ) -> dict[str, Any] | None:
        self.stop_layers.append(stopped_at_layer)
        self.calls.append(filename)
        await self.release.wait()
        return self.payload


def test_printer_download_waits_for_the_print_to_end() -> None:
    """
    The printer answers "device busy" mid-print, so the read waits for idle.

    It stops reporting the job then; the job seen while printing is read, and
    its data keeps the task id and how the print ended.
    """

    async def run() -> None:
        downloader = _FakeDownloader(PROXY_PAYLOAD)
        client = _printing(_make_client(downloader))  # type: ignore[arg-type]

        client._maybe_fetch_gcode_filament("/local/done.gcode", "task-1")
        await asyncio.gather(*client._background_tasks)
        assert downloader.calls == []

        _ended(client, "/local/done.gcode")
        await asyncio.gather(*client._background_tasks)
        assert downloader.calls == ["/local/done.gcode"]
        data = client.printer_data.gcode_filament_data
        assert data is not None
        assert data.task_id == "task-1"
        assert data.print_result == "complete"

    asyncio.run(run())


def test_no_job_seen_printing_means_nothing_to_read() -> None:
    """An idle printer after an HA restart reports no job, so none is read."""

    async def run() -> None:
        downloader = _FakeDownloader(PROXY_PAYLOAD)
        client = _make_client(downloader)  # type: ignore[arg-type]
        client.printer_data.status.current_status = ElegooMachineStatus.IDLE

        client._maybe_fetch_gcode_filament(None, None)
        await asyncio.gather(*client._background_tasks)

        assert downloader.calls == []

    asyncio.run(run())


def test_proxy_is_asked_while_idle() -> None:
    """The proxy request is cheap and keeps no print-status gate."""

    async def run() -> None:
        proxy = _FakeGcodeProxy(PROXY_PAYLOAD)
        client = _make_client(proxy)
        client.printer_data.status.current_status = ElegooMachineStatus.IDLE

        client._maybe_fetch_gcode_filament("CC1_benchy.gcode", "task-1")
        await asyncio.gather(*client._background_tasks)
        assert proxy.calls == ["CC1_benchy.gcode"]

    asyncio.run(run())


def test_no_retry_while_a_fetch_is_running() -> None:
    """A fetch slower than the retry window is not joined by a second one."""

    async def run() -> None:
        downloader = _SlowDownloader(None)
        client = _make_client(downloader)  # type: ignore[arg-type]

        _ended(client, "/local/big.gcode")
        await asyncio.sleep(0)
        client._gcode_filament_attempt_at = time.monotonic() - 120
        client._maybe_fetch_gcode_filament(None, None)
        await asyncio.sleep(0)
        assert downloader.calls == ["/local/big.gcode"]

        downloader.release.set()
        await asyncio.gather(*client._background_tasks)

    asyncio.run(run())


def test_file_without_usage_lines_is_not_read_again() -> None:
    """An empty dict means the file holds no per-slot data: the job is done."""

    async def run() -> None:
        downloader = _FakeDownloader({})
        client = _make_client(downloader)  # type: ignore[arg-type]

        _ended(client)
        await _retry_until_settled(client, tries=3)
        await asyncio.gather(*client._background_tasks)

        assert downloader.calls == ["/local/missing.gcode"]
        assert client.printer_data.gcode_filament_data is None

    asyncio.run(run())


def test_disconnect_cancels_a_running_fetch() -> None:
    """A reload stops the old client's download instead of leaving it running."""

    async def run() -> None:
        downloader = _SlowDownloader(PROXY_PAYLOAD)
        client = _make_client(downloader)  # type: ignore[arg-type]

        _ended(client, "/local/big.gcode")
        await asyncio.sleep(0)
        task = client._gcode_filament_task
        assert task is not None
        assert not task.done()

        await client.disconnect()

        assert task.cancelled()
        assert client.printer_data.gcode_filament_data is None

    asyncio.run(run())


def test_a_reprint_of_the_same_file_reads_it_again() -> None:
    """'Print again' is a new task id: its data clears, then is read at its end."""

    async def run() -> None:
        downloader = _FakeDownloader(PROXY_PAYLOAD)
        client = _make_client(downloader)  # type: ignore[arg-type]

        _ended(client, "/local/part.gcode", "task-1")
        await asyncio.gather(*client._background_tasks)
        assert client.printer_data.gcode_filament_data is not None

        _printing(client)
        client._maybe_fetch_gcode_filament("/local/part.gcode", "task-2")
        assert client.printer_data.gcode_filament_data is None

        _ended(client, "/local/part.gcode", "task-2")
        await asyncio.gather(*client._background_tasks)
        assert downloader.calls == ["/local/part.gcode"] * 2
        data = client.printer_data.gcode_filament_data
        assert data is not None
        assert data.task_id == "task-2"

    asyncio.run(run())


def test_proxy_data_through_a_resumed_error_ends_as_the_whole_print() -> None:
    """An error (an opened cover) that is resumed: the print counts whole."""
    # The data fetched mid-print is relabelled on every status update.

    async def run() -> None:
        client = _make_client(_FakeGcodeProxy(PROXY_PAYLOAD))
        print_info = client.printer_data.status.print_info

        _printing(client)
        print_info.status = ElegooPrintStatus.PRINTING
        client._maybe_fetch_gcode_filament("/local/part.gcode", "task-1")
        await asyncio.gather(*client._background_tasks)
        for status in (
            ElegooPrintStatus.ERROR,
            ElegooPrintStatus.PRINTING,
            ElegooPrintStatus.COMPLETE,
        ):
            print_info.status = status
            client._maybe_fetch_gcode_filament("/local/part.gcode", "task-1")
        client.printer_data.status.current_status = ElegooMachineStatus.IDLE
        client._maybe_fetch_gcode_filament(None, None)

        filament = client.printer_data.gcode_filament_data
        assert filament is not None
        assert (filament.print_result, filament.usage) == ("complete", "whole_print")

    asyncio.run(run())


def test_printer_download_retries_on_the_download_interval() -> None:
    """A failed printer download waits DOWNLOAD_RETRY_SECONDS, not the proxy's."""

    async def run() -> None:
        downloader = _FakeDownloader(None)
        client = _make_client(downloader)  # type: ignore[arg-type]

        _ended(client)
        await asyncio.gather(*client._background_tasks)
        with patch(f"{ElegooPrinterClient.__module__}.DOWNLOAD_RETRY_SECONDS", 600):
            client._gcode_filament_attempt_at = time.monotonic() - 120
            client._maybe_fetch_gcode_filament(None, None)
            assert len(downloader.calls) == 1
            client._gcode_filament_attempt_at = time.monotonic() - 601
            client._maybe_fetch_gcode_filament(None, None)
        await asyncio.gather(*client._background_tasks)

        assert len(downloader.calls) == 2

    asyncio.run(run())


def test_a_job_reported_while_idle_keeps_the_last_prints_data() -> None:
    """A rebooted printer can name a job without printing it."""

    async def run() -> None:
        downloader = _FakeDownloader(PROXY_PAYLOAD)
        client = _make_client(downloader)  # type: ignore[arg-type]

        _ended(client, filename="/local/part.gcode")
        await asyncio.gather(*client._background_tasks)
        client._maybe_fetch_gcode_filament("/local/other.gcode", "task-2")
        await asyncio.gather(*client._background_tasks)

        filament = client.printer_data.gcode_filament_data
        assert filament is not None
        assert filament.task_id == "task-1"
        assert downloader.calls == ["/local/part.gcode"]

    asyncio.run(run())


def _saved_mid_print(layer: int) -> dict[str, Any]:
    """Return what a client saves once it saw the job print up to ``layer``."""
    client = _make_client(_FakeDownloader(PROXY_PAYLOAD))  # type: ignore[arg-type]
    _printing(client)
    client.printer_data.status.print_info.current_layer = layer
    client._maybe_fetch_gcode_filament("/local/part.gcode", "task-1")
    state = client.gcode_job_state()
    assert state is not None
    return state


def _history(client: ElegooPrinterClient, task_status: int, layer: int) -> AsyncMock:
    """Answer a history detail request (cmd 321) as the printer does."""

    async def reply(_cmd: int, data: dict[str, Any] | None = None) -> None:
        task_id = (data or {})["Id"][0]
        client._print_history_detail_handler(
            {
                "HistoryDetailList": [
                    {
                        "TaskId": task_id,
                        "TaskStatus": task_status,
                        "AlreadyPrintLayer": layer,
                    }
                ]
            }  # type: ignore[typeddict-item]
        )

    return AsyncMock(side_effect=reply)


def test_a_read_job_comes_back_with_its_data_after_a_restart() -> None:
    """The last print's data stays on the sensors, and is not read again."""

    async def run() -> None:
        before = _make_client(_FakeDownloader(PROXY_PAYLOAD))  # type: ignore[arg-type]
        _ended(before)
        await asyncio.gather(*before._background_tasks)

        downloader = _FakeDownloader(PROXY_PAYLOAD)
        after = _make_client(downloader)  # type: ignore[arg-type]
        after.restore_gcode_job(before.gcode_job_state())
        after.printer_data.status.current_status = ElegooMachineStatus.IDLE
        after._maybe_fetch_gcode_filament(None, None)
        await asyncio.gather(*after._background_tasks)

        assert downloader.calls == []
        filament = after.printer_data.gcode_filament_data
        assert filament is not None
        assert filament.per_slot_grams == [0.0, 0.0, 0.0, 1.4]
        assert filament.task_id == "task-1"
        assert filament.print_result == "complete"

    asyncio.run(run())


def test_a_print_stopped_while_away_is_read_up_to_the_history_layer() -> None:
    """The CC1 history has the exact layer the print stopped at."""

    async def run() -> None:
        downloader = _FakeDownloader(PROXY_PAYLOAD)
        after = _make_client(downloader)  # type: ignore[arg-type]
        after.restore_gcode_job(_saved_mid_print(12))
        after.printer_data.status.current_status = ElegooMachineStatus.IDLE
        with patch.object(after, "_send_printer_cmd", _history(after, 3, 40)):
            after._maybe_fetch_gcode_filament(None, None)
            await asyncio.gather(*after._background_tasks)

        assert downloader.stop_layers == [40]
        filament = after.printer_data.gcode_filament_data
        assert filament is not None
        assert filament.print_result == "stopped"

    asyncio.run(run())


def test_a_print_running_after_a_restart_is_followed_on() -> None:
    """No history is asked: the end is seen as usual."""

    async def run() -> None:
        downloader = _FakeDownloader(PROXY_PAYLOAD)
        after = _make_client(downloader)  # type: ignore[arg-type]
        after.restore_gcode_job(_saved_mid_print(12))
        history = _history(after, 1, 0)
        with patch.object(after, "_send_printer_cmd", history):
            _ended(after, "/local/part.gcode")
            await asyncio.gather(*after._background_tasks)

        history.assert_not_awaited()
        assert downloader.stop_layers == [None]

    asyncio.run(run())


def test_the_job_and_its_data_are_handed_on_to_be_saved() -> None:
    """Once read, the data is saved with the job."""

    async def run() -> None:
        client = _make_client(_FakeDownloader(PROXY_PAYLOAD))  # type: ignore[arg-type]
        saved: list[dict[str, Any]] = []
        client.on_gcode_job_change = saved.append

        _ended(client)
        await asyncio.gather(*client._background_tasks)

        assert saved[-1]["job"]["ended"]
        assert saved[-1]["payload"] == PROXY_PAYLOAD

    asyncio.run(run())


def test_a_print_completed_while_out_of_reach_is_read_whole() -> None:
    """No end status was seen, only idle again: the history says it completed."""

    async def run() -> None:
        downloader = _FakeDownloader(PROXY_PAYLOAD)
        client = _make_client(downloader)  # type: ignore[arg-type]
        _printing(client)
        client.printer_data.status.print_info.status = ElegooPrintStatus.PRINTING
        client.printer_data.status.print_info.current_layer = 12
        client._maybe_fetch_gcode_filament("/local/part.gcode", "task-1")
        client.printer_data.status.current_status = ElegooMachineStatus.IDLE
        with patch.object(client, "_send_printer_cmd", _history(client, 1, 80)):
            client._maybe_fetch_gcode_filament(None, None)
            await asyncio.gather(*client._background_tasks)

        assert downloader.stop_layers == [None]
        filament = client.printer_data.gcode_filament_data
        assert filament is not None
        assert filament.print_result == "complete"

    asyncio.run(run())


def test_the_history_is_asked_again_not_read_from_the_mid_print_cache() -> None:
    """
    The detail cached for the thumbnail while printing has no result yet.

    Read from it, a print that completed while out of reach would stay
    unknown and be replayed only up to the last layer seen.
    """

    async def run() -> None:
        downloader = _FakeDownloader(PROXY_PAYLOAD)
        client = _make_client(downloader)  # type: ignore[arg-type]
        _printing(client)
        client.printer_data.status.print_info.status = ElegooPrintStatus.PRINTING
        client.printer_data.status.print_info.current_layer = 12
        client._maybe_fetch_gcode_filament("/local/part.gcode", "task-1")
        client._print_history_detail_handler(
            {
                "HistoryDetailList": [
                    {"TaskId": "task-1", "TaskStatus": 0, "AlreadyPrintLayer": 12}
                ]
            }  # type: ignore[typeddict-item]
        )
        client.printer_data.status.current_status = ElegooMachineStatus.IDLE
        with patch.object(client, "_send_printer_cmd", _history(client, 1, 80)):
            client._maybe_fetch_gcode_filament(None, None)
            await asyncio.gather(*client._background_tasks)

        assert downloader.stop_layers == [None]
        filament = client.printer_data.gcode_filament_data
        assert filament is not None
        assert filament.print_result == "complete"

    asyncio.run(run())


def test_a_dropped_connection_then_idle_is_settled_by_the_history() -> None:
    """Seen printing, connection lost, back with the printer idle."""

    async def run() -> None:
        downloader = _FakeDownloader(PROXY_PAYLOAD)
        client = _make_client(downloader)  # type: ignore[arg-type]
        _printing(client)
        client.printer_data.status.print_info.status = ElegooPrintStatus.PRINTING
        client.printer_data.status.print_info.current_layer = 12
        client._maybe_fetch_gcode_filament("/local/part.gcode", "task-1")
        await client.disconnect()
        client.printer_data.status.current_status = ElegooMachineStatus.IDLE
        with patch.object(client, "_send_printer_cmd", _history(client, 1, 80)):
            client._maybe_fetch_gcode_filament(None, None)
            await asyncio.gather(*client._background_tasks)

        assert downloader.stop_layers == [None]
        filament = client.printer_data.gcode_filament_data
        assert filament is not None
        assert filament.print_result == "complete"

    asyncio.run(run())


def test_no_answer_for_the_print_leaves_the_cached_entry_unused() -> None:
    """The cached mid-print entry is kept for its other readers, not read."""

    async def run() -> None:
        downloader = _FakeDownloader(PROXY_PAYLOAD)
        client = _make_client(downloader)  # type: ignore[arg-type]
        _printing(client)
        client.printer_data.status.print_info.status = ElegooPrintStatus.PRINTING
        client.printer_data.status.print_info.current_layer = 12
        client._maybe_fetch_gcode_filament("/local/part.gcode", "task-1")
        client._print_history_detail_handler(
            {
                "HistoryDetailList": [
                    {"TaskId": "task-1", "TaskStatus": 0, "AlreadyPrintLayer": 12}
                ]
            }  # type: ignore[typeddict-item]
        )
        cached = client.printer_data.print_history["task-1"]
        client.printer_data.status.current_status = ElegooMachineStatus.IDLE
        with patch.object(client, "_send_printer_cmd", AsyncMock()):
            client._maybe_fetch_gcode_filament(None, None)
            await asyncio.gather(*client._background_tasks)

        assert client.printer_data.print_history["task-1"] is cached
        filament = client.printer_data.gcode_filament_data
        assert filament is not None
        assert filament.print_result is None

    asyncio.run(run())
