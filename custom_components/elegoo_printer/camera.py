"""Camera platform for Elegoo printer."""

import asyncio
import contextlib
import itertools
import shlex
import weakref
from collections.abc import Iterable
from http import HTTPStatus
from typing import TYPE_CHECKING

from aiohttp import web
from haffmpeg.camera import CameraMjpeg
from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.components.ffmpeg import (
    DOMAIN,
    async_get_image,
)
from homeassistant.components.mjpeg.camera import MjpegCamera
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_aiohttp_proxy_stream
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from propcache.api import cached_property

from custom_components.elegoo_printer.const import (
    CC2_VIDEO_PATH,
    CC2_VIDEO_PORT,
    CONF_CAMERA_ENABLED,
    CONF_RTSP_TRANSPORT,
    DEFAULT_RTSP_TRANSPORT,
    LOGGER,
    VIDEO_ENDPOINT,
    VIDEO_PORT,
)
from custom_components.elegoo_printer.data import ElegooPrinterConfigEntry
from custom_components.elegoo_printer.definitions import (
    PRINTER_FFMPEG_CAMERAS,
    PRINTER_MJPEG_CAMERAS,
    ElegooPrinterSensorEntityDescription,
)
from custom_components.elegoo_printer.entity import ElegooPrinterEntity
from custom_components.elegoo_printer.jupiter2.client import Jupiter2Client
from custom_components.elegoo_printer.sdcp.models.enums import (
    ElegooVideoStatus,
    PrinterType,
)
from custom_components.elegoo_printer.sdcp.models.printer import PrinterData

from .coordinator import ElegooDataUpdateCoordinator

if TYPE_CHECKING:
    from custom_components.elegoo_printer.websocket.client import ElegooPrinterClient

# Graceful ffmpeg shutdown timeouts
FFMPEG_QUIT_TIMEOUT = 10  # seconds to wait after sending 'q' to ffmpeg
FFMPEG_TERMINATE_TIMEOUT = 5  # seconds to wait after SIGTERM before SIGKILL
NATIVE_STREAM_IDLE_TIMEOUT = 600  # 10 minutes — clear native stream flag after idle
IDLE_WATCHDOG_INTERVAL = 60  # seconds between idle checks
# The printer reports its video stream connections periodically (about every
# two seconds on both transports). Before releasing the shared video stream,
# wait one reporting cycle and re-check, so a client that connected during our
# own grab is reflected in the count and does not get cut off.
STREAM_DISABLE_SETTLE_SECONDS = 3.0
# When the entity is torn down while another client still holds the shared
# video stream, a bounded background task keeps retrying the release so the
# stream is not left enabled forever once that client leaves.
CLEANUP_RETRY_INTERVAL_SECONDS = 60.0
CLEANUP_RETRY_ATTEMPTS = 10  # roughly 10 minutes

# Config entries whose shared printer video still owes a release, mapped to the
# entity id that left it enabled.
#
# Unloading the integration tears the camera entity down *before* the printer
# client is disconnected, so the only release that ever reaches the teardown
# retry is one a foreign viewer is blocking. That release can then be stranded
# two ways, and both park it here rather than ending with the printer enabled:
# the retry loses its live connection, so nothing is left for the remaining
# attempts to act through, or it runs out of attempts while the viewer is still
# holding the stream through a connection that stayed up. Either way the next
# camera entity built for the same config entry adopts the debt and finishes the
# job through its own connected client.
#
# It is module level because nothing else spans the gap between the unload that
# records the debt and the setup that adopts it: the recording entity is gone and
# the entry keeps no runtime data in between. It deliberately does NOT use
# ``entry.async_on_unload()`` — core drains that callback list right after
# ``async_unload_entry()`` returns, which is the very unload that records the
# debt, so it would wipe the handover before any reload could use it.
#
# Three paths keep it bounded, and together they cover every way a key can be
# left behind:
# - a release that lands clears the entry — both the retry (stream off) and a
#   teardown that pays the debt itself (see _cleanup_video_lifecycle),
# - a retry that gives up on a removed entry clears it (see _abandon_video_release),
# - and an entry removed while its parked release is nobody's business any more —
#   the retry already exhausted its attempts, so nothing is watching for the
#   removal — is forgotten by the integration's async_remove_entry hook, which
#   calls forget_pending_video_release() below.
#
# So a leftover key is never the only thing remembering the debt. An exhausted
# retry leaves the entry registered (a reload can still revive it and pay), and
# if that entry is later removed the hook forgets it; a teardown that cancels a
# retry without releasing the stream either schedules the next one or leaves the
# stream off, and in both cases a removal still goes through the hook.
#
# An entry id is never reused, so at most one short string is held per printer
# that is between connections.
_pending_video_releases: dict[str, str] = {}

# Camera entities currently attached to Home Assistant, grouped by config entry.
#
# Viewer counts are entity state (an MJPEG stream and an image grab belong to the
# entity that served them) but the decision they gate is the config entry's: the
# printer reports one connection count for the shared video stream, and the
# teardown retry that releases it deliberately outlives the entity that started
# it and acts through the replacement entity's client. Asked whether the stream
# still has a viewer of ours, such a retry must be told about the viewers of the
# entity that is now actually serving them — reading only its own counters, which
# teardown has zeroed, would let it disable a stream the live entity is using.
#
# So this maps an entry to its live entities and the counters are read from the
# entities themselves:
# - the entities are stored weakly and dropped at teardown, so a torn-down entity
#   is absent and contributes nothing (correct — it genuinely has no viewers),
#   while the replacement entity registered at its own ``async_added_to_hass`` and
#   is visible to the retry that outlived the old one, and
# - no entity ever writes another entity's counters, only its own at enable and
#   disable time, so one entity's teardown cannot clear a sibling's counts and
#   quietly disarm the guard that protects the viewers that sibling is serving.
#
# Two paths keep it bounded, and neither holds an entity past its lifetime:
# - an entity unregisters itself on teardown (see async_will_remove_from_hass),
#   and the weak references drop anything that was removed without ever reaching
#   that hook,
# - and an entry that is removed has its whole group dropped by the integration's
#   ``async_remove_entry`` hook, which calls forget_pending_video_release() below.
#
# So a group is never the only thing pointing at an entity, and an entity can
# never be kept alive by being tracked here.
_video_viewers_by_entry: dict[str, weakref.WeakSet["ElegooVideoStreamLifecycle"]] = {}

# Whether an entry's shared printer video is currently enabled, by config entry.
#
# The printer's video stream is a single on/off resource per printer, shared by
# every client (the MJPEG camera, still-image grabs, the native stream and
# foreign viewers such as the Elegoo Slicer), so "is it on" is the config
# entry's fact and not any one entity's: an entity inherits it at construction
# and a teardown retry that outlived its entity reads it through its successor.
#
# It cannot live in ``entry.runtime_data``, which core deletes on unload,
# because it has to survive the unload: while a foreign viewer holds the stream
# the unload cannot disable it, and the entity the reload builds must know it is
# still on instead of trusting constructor defaults. Module level is what
# survives. It must not live on the config entry object either — that object is
# core's, and an integration does not get to hang attributes on it (#425).
#
# One path bounds it, and it is the same one its two siblings use: an entry that
# is removed has its flag dropped by the integration's ``async_remove_entry``
# hook, which calls forget_pending_video_release() below. That hook cannot be
# undone by asking: reads never create a record (see
# ``_read_video_stream_state``), so a stray read — the retry performs one at the
# top of every tick, including for an entry removed since the tick began —
# answers from the entity's own copy instead of putting the dropped key back.
# A WRITE can still create a record for an entry removed a moment earlier (a
# video enable racing the hook), and nothing collects that one boolean — but
# entry ids are never reused, so no future entity will ever read it either.
#
# An entry id is never reused, so at most one boolean is held per printer that
# is between connections, and a reload reads the same key it had before.
_video_stream_state_by_entry: dict[str, dict[str, bool]] = {}

# One lock per config entry that serializes enabling and disabling the shared
# printer video (#463).
#
# Enable and disable are both awaited round trips to the printer. Without a
# lock, a grab that enables the stream while a disable is in flight can let the
# two finish in the wrong order: the printer ends up with the video off while
# the shared flag says it is on, so every later grab takes the "already
# enabled" fast path and nothing works until the entry is reloaded. Holding the
# lock across the command and the flag update keeps the flag in step with the
# last command the printer actually received.
#
# Weak values: every camera entity keeps a strong reference to its entry's lock
# (``_video_toggle_lock``), so the lock lives exactly as long as some entity of
# the entry does and needs no cleanup hook. Entities of the same entry that are
# alive at the same time — including a reload's replacement while the old
# entity's teardown retry is still running — share one lock.
_video_toggle_locks: "weakref.WeakValueDictionary[str, asyncio.Lock]" = (
    weakref.WeakValueDictionary()
)


def _record_pending_video_release(entry_id: str, entity_id: str) -> None:
    """
    Park an unpaid video release for the next entity of this entry.

    Arguments:
        entry_id: Config entry whose printer video is still enabled.
        entity_id: Entity that left the stream enabled, for the log line.

    """
    _pending_video_releases[entry_id] = entity_id


def _pending_video_release_entity(entry_id: str) -> str | None:
    """Return the entity that owes a release for this entry, if any."""
    return _pending_video_releases.get(entry_id)


def _clear_pending_video_release(entry_id: str) -> None:
    """Forget a pending release once it has been paid or given up on."""
    _pending_video_releases.pop(entry_id, None)


def _video_stream_state(entry_id: str) -> dict[str, bool]:
    """
    Return the shared video state of an entry, creating it on first use.

    The WRITE path, and the only thing allowed to add a key: creation belongs to
    the side that has something to say about the stream, not to whoever asks.
    A reader goes through ``_read_video_stream_state`` instead, because a
    creating read resurrects the record the removal hook just dropped — see the
    registry's own comment.

    Arguments:
        entry_id: Config entry whose shared printer video is being written to.

    """
    state = _video_stream_state_by_entry.get(entry_id)
    if state is None:
        state = {"enabled": False}
        _video_stream_state_by_entry[entry_id] = state
    return state


def _read_video_stream_state(entry_id: str) -> dict[str, bool] | None:
    """
    Return an entry's stored video state, or None when it has no record.

    The READ path, and deliberately non-creating. ``_async_cleanup_retry`` reads
    the flag at the top of every tick, so a creating read was a leak with a
    warning attached: the removal hook pops the entry, the next stray read puts
    ``{"enabled": False}`` back, and nothing is left to collect it — removal is
    terminal, so no future hook will ever name that entry id again. It also
    falsified the registry's guarantee that a removed entry's flag cannot be
    read, since a read of a gone entry answered from a record it had just made.

    Returning None rather than a default keeps the two cases distinguishable for
    the caller: "this entry never said anything" and "this entry said OFF" are
    different facts, and only the second one deserves a key.

    Arguments:
        entry_id: Config entry whose shared printer video is being asked about.

    """
    return _video_stream_state_by_entry.get(entry_id)


@callback
def forget_pending_video_release(entry_id: str) -> None:
    """
    Forget everything this integration parked for an entry that is gone.

    The public edge of the three per-entry registries, called by the
    integration's ``async_remove_entry`` hook: the handover registry keeps the
    entry id, the viewer registry keeps the group of camera entities that were
    live for it, and the video state registry keeps whether that entry's shared
    printer video was left enabled.

    A release parked for a removed config entry can never be paid — there is no
    printer connection left to disable the stream with, and no future entity for
    an entry id that is gone — so keeping the key would only leak it. That is the
    case the teardown retry cannot see: once the retry has exhausted its
    attempts nothing is left to observe the removal, and removal is the only hook
    core guarantees for it. The viewer group has the same shape of problem: an
    entity is unregistered by its own teardown, but an entry whose entities were
    torn down without that hook running would otherwise keep its (weak, so
    entity-free) group key forever.

    Idempotent and side-effect free: an entry with nothing parked is a no-op, so
    it is safe to call for every removal. It touches no printer — the client is
    already disconnected by ``async_unload_entry``, which core always runs first.

    It does drop the entry's shared enabled flag, which the unload path must not
    do. Unload has to leave the flag set so the entity a reload builds knows the
    stream is still on; removal is terminal, so there is no rebuilt entity left to
    mislead and nothing left that can ever turn the stream off. That is why
    forgetting an enabled flag here is loud: it is the only notice an operator
    gets that a removed printer's video may stay enabled.

    Arguments:
        entry_id: Config entry being removed.

    """
    _clear_pending_video_release(entry_id)
    _video_viewers_by_entry.pop(entry_id, None)
    state = _video_stream_state_by_entry.pop(entry_id, None)
    if state is not None and state.get("enabled"):
        LOGGER.warning(
            "Forgetting the video state of config entry %s while its shared "
            "printer video was still enabled: the entry has been removed, so "
            "nothing is left to disable the stream. The printer video may stay "
            "enabled until the printer is rebooted.",
            entry_id,
        )


class ElegooCameraMjpeg(CameraMjpeg):
    """
    CameraMjpeg with graceful shutdown: quit -> SIGTERM -> SIGKILL.

    ffmpeg's RTSP demuxer sends RTSP TEARDOWN on SIGTERM, which tells the
    printer to decrement its session counter. SIGKILL bypasses this entirely.
    """

    async def close(self, shutdown_timeout: int = FFMPEG_QUIT_TIMEOUT) -> None:
        """
        Stop ffmpeg with graceful shutdown sequence.

        Arguments:
            shutdown_timeout: Seconds to wait after sending 'q' before SIGTERM.

        """
        if not self.is_running:
            self._clear()
            return

        # Step 1: Send 'q' to ffmpeg stdin (ffmpeg's interactive quit)
        quit_timed_out = False
        try:
            self._proc.stdin.write(b"q")
            async with asyncio.timeout(shutdown_timeout):
                await self._proc.wait()
        except (BrokenPipeError, RuntimeError, OSError):
            # stdin is closed or process already died — skip to SIGTERM
            LOGGER.debug("FFmpeg stdin unavailable, skipping to SIGTERM")
        except asyncio.TimeoutError:
            quit_timed_out = True
        else:
            LOGGER.debug("Closed FFmpeg process gracefully (quit)")
            self._clear()
            return

        if not quit_timed_out and not self.is_running:
            # Process may have already exited after stdin error
            self._clear()
            return

        # Step 2: SIGTERM — ffmpeg sends RTSP TEARDOWN on SIGTERM
        try:
            self._proc.terminate()  # SIGTERM
            async with asyncio.timeout(FFMPEG_TERMINATE_TIMEOUT):
                await self._proc.wait()
            LOGGER.debug("Closed FFmpeg process (SIGTERM)")
        except ProcessLookupError:
            # Process already exited — treat as success
            LOGGER.debug("FFmpeg process already exited during SIGTERM")
        except asyncio.TimeoutError:
            # Step 3: SIGKILL as absolute last resort
            LOGGER.warning("SIGTERM timed out, escalating to SIGKILL")
            self.kill()  # reuse base class SIGKILL + background communicate task

        self._clear()


class ElegooVideoStreamLifecycle(ElegooPrinterEntity):
    """
    Ref-counted lifecycle for the printer's video stream.

    Printers advertise a fixed number of concurrent video stream
    connections (num_video_stream_connected vs. max_video_stream_allowed)
    and once the stream is enabled it stays active on the printer side
    until explicitly disabled. Leaving it enabled with no viewers occupies
    a slot (which can block other consumers and requires a printer reboot
    to release), so this mixin:

    - Enables the video when the first viewer (MJPEG stream, transient
      image grab, or native stream) appears
    - Disables it when the last viewer disconnects, but only once the
      printer reports no other (untracked) stream connection — a foreign
      viewer such as the Elegoo Slicer must not be cut off. The viewers it
      counts are the config entry's, across every live camera entity of that
      entry, so a release never trusts the counters of an entity that has
      already been replaced (see _video_viewers_by_entry)
    - An idle watchdog re-attempts failed disables and clears stale
      native stream flags
    - Disables on entity removal to clean up residual state
    - Hands a release that a foreign viewer still blocks to the next camera
      entity of the same config entry (see _pending_video_releases)

    The mixin does not own entity state. Camera classes call
    ``_init_video_lifecycle(client)`` inside their own ``__init__`` once
    ``self._printer_client`` is available, and the entity shares its viewers
    from ``async_added_to_hass`` until it is removed.
    """

    # Opt-in: while set, the shared printer video is not disabled while the
    # printer reports connections this config entry does not own (see
    # _has_external_video_viewers). Left off for the resin stream camera, whose
    # still-image path can leave one of its own RTSP sessions behind — that
    # session would otherwise be mistaken for an external viewer and never
    # released.
    _keep_stream_for_external_viewers = False

    def _init_video_lifecycle(self, client: "ElegooPrinterClient") -> None:
        """Initialize stream lifecycle state on this camera entity."""
        self._printer_client = client
        self._active_mjpeg_streams = 0
        self._transient_viewers = 0
        self._native_stream_active = False
        self._local_stream_state: dict[str, bool] = {"enabled": False}
        # Per-entity: the stream URL/video info has been fetched by this
        # entity. The shared enabled flag can be inherited from a previous
        # entity (reload), but a fresh entity must still refresh its own
        # URL once instead of trusting its constructor fallback.
        self._stream_ready = False
        self._last_activity = 0.0
        self._idle_watchdog_task = None
        self._cleanup_retry_task = None
        # Strong reference to the entry's toggle lock (see _video_toggle_locks);
        # resolved on first use, when the entity is attached to its entry.
        self._toggle_lock: asyncio.Lock | None = None

    def _video_toggle_lock(self) -> asyncio.Lock:
        """
        Return the lock that serializes enable/disable for this entry's video.

        Shared by every live camera entity of the config entry; an entity that
        is not attached to an entry gets its own.
        """
        if self._toggle_lock is None:
            entry_id = self._config_entry_id()
            if entry_id is None:
                self._toggle_lock = asyncio.Lock()
            else:
                lock = _video_toggle_locks.get(entry_id)
                if lock is None:
                    lock = asyncio.Lock()
                    _video_toggle_locks[entry_id] = lock
                self._toggle_lock = lock
        return self._toggle_lock

    async def _wait_for_video_toggle(self) -> None:
        """
        Wait until no enable/disable of this entry's video is in flight.

        A viewer that joins while another one is still enabling the stream
        must not read the stream URL before that enable has finished.
        """
        lock = self._video_toggle_lock()
        if lock.locked():
            async with lock:
                pass

    def _is_over_capacity(self) -> bool:
        """Check if the printer is over capacity."""
        attrs = self._printer_client.printer_data.attributes
        num_connected = getattr(attrs, "num_video_stream_connected", 0) or 0
        max_allowed = getattr(attrs, "max_video_stream_allowed", 0) or 0
        return max_allowed > 0 and num_connected >= max_allowed

    def _has_active_viewers(self) -> bool:
        """
        Check if any viewer type is active on this entity's config entry.

        Viewers are counted across every live camera entity of the entry, not
        just this one, so a release is never cut off because the entity asking
        happens to be the one whose counters have already been reset (see
        _entry_video_viewer_counts).
        """
        mjpeg_streams, transient_viewers, native_streams = (
            self._entry_video_viewer_counts()
        )
        return bool(mjpeg_streams or transient_viewers or native_streams)

    def _own_video_viewer_count(self) -> int:
        """
        Count the video viewers this config entry is currently tracking.

        "Own" is per entry rather than per entity: the printer reports one
        connection count for the shared stream, so every connection this entry's
        live entities track is ours, whichever entity served it.
        """
        mjpeg_streams, transient_viewers, native_streams = (
            self._entry_video_viewer_counts()
        )
        return mjpeg_streams + transient_viewers + native_streams

    def _local_video_viewer_counts(self) -> tuple[int, int, int]:
        """
        Return this entity's own (mjpeg, transient, native) viewer counts.

        Read with getattr because the counts are looked up on entities this one
        only knows as lifecycle peers; a subject that never ran the lifecycle
        init simply tracks no viewers.
        """
        return (
            getattr(self, "_active_mjpeg_streams", 0) or 0,
            getattr(self, "_transient_viewers", 0) or 0,
            1 if getattr(self, "_native_stream_active", False) else 0,
        )

    def _entry_video_viewer_entities(self) -> Iterable["ElegooVideoStreamLifecycle"]:
        """
        Return the live camera entities whose viewers this entry shares.

        That is this entity plus every other entity still registered for its
        config entry (see _video_viewers_by_entry), so:
        - an entity that was never attached to an entry — a bare lifecycle
          subject — keeps answering for its own viewers exactly as it always did,
        - a live entity sees its own viewers and its siblings' as one shared
          stream, counted once each, and
        - an entity torn down before this one was removed is still registered
          nowhere, so it contributes nothing on its own account; it is only
          counted while it is the one asking, which is what lets a retry that
          outlived it read the replacement entity's viewers instead of its own
          zeroed counters.
        """
        entities: Iterable[ElegooVideoStreamLifecycle] = (self,)
        entry_id = self._config_entry_id()
        if entry_id is not None:
            peers = _video_viewers_by_entry.get(entry_id)
            if peers is not None:
                if not peers:
                    # Every entity of this group has been dropped, so the entry
                    # has nothing left to share: the key goes now rather than
                    # sitting empty until the entry is removed. An entity can be
                    # untracked without ever reaching its teardown hook only if
                    # core never removed it properly, which is why the read path
                    # prunes instead of trusting the unregister path alone.
                    _video_viewers_by_entry.pop(entry_id, None)
                else:
                    entities = itertools.chain(
                        entities, (peer for peer in peers if peer is not self)
                    )
        return entities

    def _entry_video_viewer_counts(self) -> tuple[int, int, int]:
        """
        Sum the (mjpeg, transient, native) viewers of this entry's live entities.

        Every viewer count is read straight from the entity tracking it, so an
        entity's teardown can only ever zero its own numbers: a sibling keeps
        reporting the viewers it is actually serving. A released weak reference
        is simply gone, and the sets prune themselves when they are read.
        """
        mjpeg_streams = transient_viewers = native_streams = 0
        for entity in self._entry_video_viewer_entities():
            local = entity._local_video_viewer_counts()  # noqa: SLF001
            mjpeg_streams += local[0]
            transient_viewers += local[1]
            native_streams += local[2]
        return mjpeg_streams, transient_viewers, native_streams

    def _register_video_viewers(self) -> None:
        """
        Publish this entity's viewers to the rest of its config entry.

        Called when the entity joins Home Assistant, so a retry that outlived a
        previous entity of the same entry can see the viewers this one serves.
        Detached entities have no entry to publish under and stay private.
        """
        entry_id = self._config_entry_id()
        if entry_id is None:
            return
        _video_viewers_by_entry.setdefault(entry_id, weakref.WeakSet()).add(self)

    def _unregister_video_viewers(self) -> None:
        """
        Stop publishing this entity's viewers, and tidy up once it was the last.

        Only this entity's own group is touched; an entry whose remaining
        entities still serve viewers keeps its group. The entry id is resolved
        through the coordinator, so an entity whose entry is already gone has
        nothing left to clean here — that is what the integration's
        ``async_remove_entry`` hook forgets for the whole entry at once.
        """
        entry_id = self._config_entry_id()
        if entry_id is None:
            return
        peers = _video_viewers_by_entry.get(entry_id)
        if peers is None:
            return
        peers.discard(self)
        if not peers:
            _video_viewers_by_entry.pop(entry_id, None)

    def _has_external_video_viewers(self) -> bool:
        """
        Return True when the printer reports a stream we do not own.

        The printer's video stream is a single on/off resource shared by
        every client, but this entity only tracks the connections it opens
        itself. Other consumers hold their own connection that the
        integration never sees (for example the Elegoo Slicer viewing the
        chamber camera directly), so disabling the stream while they are
        connected would kill their feed. Only disable when every connection
        the printer reports belongs to us.
        """
        attrs = self._printer_client.printer_data.attributes
        try:
            connected = int(getattr(attrs, "num_video_stream_connected", 0) or 0)
        except (TypeError, ValueError):
            return False
        return connected > self._own_video_viewer_count()

    def _config_entry(self) -> "ElegooPrinterConfigEntry | None":
        """
        Return this entity's config entry, when it still has one.

        Read through the coordinator rather than cached, so an entity whose
        entry has been removed reports the entry it belonged to instead of a
        stale runtime-data reference. Returns None for an entity that was
        never attached to an entry (bare lifecycle subjects).
        """
        return getattr(getattr(self, "coordinator", None), "config_entry", None)

    def _stream_state(self) -> dict[str, bool]:
        """
        Return the WRITABLE shared printer-video state for this config entry.

        The printer video is a single resource shared with every client, so
        the enabled flag is shared too: a teardown retry can outlive the
        entity it was created for and act through the replacement camera's
        client, and both must agree on whether the stream is on. The state
        lives in ``_video_stream_state_by_entry``, keyed by entry id, which
        survives a reload; an entity that was never attached to an entry keeps
        its own copy in ``_local_stream_state``.

        This is the write side: it creates the entry's record, because writing
        is the moment the integration has something to say about the stream.
        Reading goes through ``_stream_enabled`` and a non-creating lookup, so
        that asking a removed entry's flag cannot resurrect its record.
        """
        entry_id = self._config_entry_id()
        if entry_id is None:
            return self._local_stream_state
        return _video_stream_state(entry_id)

    def _read_stream_state(self) -> dict[str, bool]:
        """
        Return this entry's shared video state without creating a record.

        Answers from the stored record when the entry has one, and from the
        entity's own copy when it does not — which is the same answer a
        freshly created ``{"enabled": False}`` record would have given, without
        leaving a key behind for an entry the removal hook has already forgotten
        (the retry reads once per tick, so a creating read re-added a removed
        entry's key and nothing left could collect it).
        """
        entry_id = self._config_entry_id()
        if entry_id is None:
            return self._local_stream_state
        state = _read_video_stream_state(entry_id)
        return self._local_stream_state if state is None else state

    @property
    def _stream_enabled(self) -> bool:
        """Whether the shared printer video is currently enabled."""
        return self._read_stream_state()["enabled"]

    @_stream_enabled.setter
    def _stream_enabled(self, value: bool) -> None:
        self._stream_state()["enabled"] = value

    async def _ensure_stream_enabled(self) -> None:
        """
        Enable printer video if not already enabled.

        Idempotent — safe to call when already enabled.
        On failure, _stream_enabled is NOT set (may retry later).

        Serialized with _disable_stream through the entry's toggle lock. The
        fast path is only trusted while no toggle is in flight: a disable that
        is still awaiting the printer will clear the flag when it finishes, so
        a caller arriving meanwhile waits for it and then enables again.
        """
        lock = self._video_toggle_lock()
        if self._stream_enabled and self._stream_ready and not lock.locked():
            return
        async with lock:
            if self._stream_enabled and self._stream_ready:
                return
            if not self._printer_client.is_connected:
                LOGGER.debug(
                    "Printer client not connected, deferring video enable for %s",
                    self.entity_id,
                )
                return
            try:
                video = await self._printer_client.get_printer_video(enable=True)
            except Exception as e:  # noqa: BLE001
                LOGGER.warning(
                    "Exception enabling printer video for %s: %s",
                    self.entity_id,
                    e,
                )
                return
            if video.status == ElegooVideoStatus.SUCCESS:
                self._stream_enabled = True
                self._stream_ready = True
                LOGGER.debug("Enabled printer video for %s", self.entity_id)
            else:
                LOGGER.warning(
                    "Failed to enable printer video for %s: %s",
                    self.entity_id,
                    video.status,
                )

    async def _disable_stream(self) -> None:
        """
        Disable printer video.

        Skipped while the printer reports a connection we do not own
        (another client is watching) or while a viewer of our own is
        active. The connection count is only reported periodically and
        briefly keeps counting our own just-finished grab, so always wait
        one reporting cycle before trusting it — after that a lingering
        count is a real external viewer, and a viewer of ours that started
        during the wait is caught by the active-viewer re-check. On
        failure, _stream_enabled stays True (video may still be on printer)
        and the idle watchdog re-attempts.

        The settle wait and the external-viewer check stay outside the
        entry's toggle lock; the final decision does not. Under the lock the
        enabled flag and our own viewers are checked again, so a viewer that
        counted itself while this disable was waiting keeps the stream, and a
        second disable running concurrently finds the flag already cleared.
        """
        if not self._stream_enabled:
            return
        if self._keep_stream_for_external_viewers:
            if STREAM_DISABLE_SETTLE_SECONDS > 0:
                await asyncio.sleep(STREAM_DISABLE_SETTLE_SECONDS)
            if self._has_active_viewers():
                # One of our own viewers started during the wait.
                return
            if self._has_external_video_viewers():
                self._log_external_viewer_skip()
                return
        async with self._video_toggle_lock():
            if (
                not self._stream_enabled
                or self._has_active_viewers()
                or (not self._printer_client.is_connected)
            ):
                # Already disabled by a concurrent call, or a viewer of ours
                # arrived while we waited for the lock. Or the printer is not reachable:
                # keep the flag
                return
            try:
                await self._printer_client.set_printer_video_stream(enable=False)
            except Exception as e:  # noqa: BLE001
                LOGGER.warning(
                    "Failed to disable printer video for %s (may be over capacity): %s",
                    self.entity_id,
                    e,
                )
                # Don't clear flag — video may still be enabled on printer
                return
            self._stream_enabled = False
            LOGGER.debug("Disabled printer video for %s", self.entity_id)

    def _log_external_viewer_skip(self) -> None:
        """Log that the disable was skipped for another client's benefit."""
        LOGGER.debug(
            "Not disabling printer video for %s: other viewer(s) connected",
            self.entity_id,
        )

    async def _get_stream_url(self) -> str | None:
        """
        Get the stream URL from cached printer data.

        Does NOT toggle the printer video — reads the URL cached by the
        last call to get_printer_video(). Callers must ensure the video
        is enabled via _ensure_stream_enabled() before calling this method.
        """
        if (not self._printer_client.is_connected) or self._is_over_capacity():
            return None
        video_url = self._printer_client.printer_data.video.video_url
        if video_url:
            LOGGER.debug(
                "stream_source: Using cached stream URL: %s",
                video_url,
            )
            return video_url
        return None

    async def _idle_watchdog_tick(self) -> None:
        """
        Run a single watchdog pass.

        1. If no viewers are active and video is enabled, attempt to
           disable it (handles failed disables from the normal
           disconnect path).
        2. If the native stream has been idle for
           NATIVE_STREAM_IDLE_TIMEOUT, clear the native-stream flag
           (allows a future disable attempt).
        """
        if self._stream_enabled and not self._has_active_viewers():
            await self._disable_stream()
        if (
            self._native_stream_active
            and self._last_activity > 0
            and asyncio.get_running_loop().time() - self._last_activity
            > NATIVE_STREAM_IDLE_TIMEOUT
        ):
            LOGGER.debug(
                "Native stream idle for %.0fs, clearing flag for %s",
                NATIVE_STREAM_IDLE_TIMEOUT,
                self.entity_id,
            )
            self._native_stream_active = False

    async def _idle_watchdog(self) -> None:
        """
        Periodically check for idle conditions and clean up.

        Runs every IDLE_WATCHDOG_INTERVAL seconds. See the tick for the
        two responsibilities (disabled-when-idle, stale native flag).
        """
        while True:
            try:
                await asyncio.sleep(IDLE_WATCHDOG_INTERVAL)
                await self._idle_watchdog_tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                LOGGER.exception("Idle watchdog error for %s", self.entity_id)

    async def _cleanup_video_lifecycle(self) -> None:
        """
        Cancel the idle watchdog and release the video stream state.

        When the shared printer video ends this teardown switched off, the
        config entry's parked release is forgotten here too: the debt has been
        paid, and a paid release must not be handed to the next entity.
        """
        if self._idle_watchdog_task is not None:
            self._idle_watchdog_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._idle_watchdog_task
            self._idle_watchdog_task = None
        # A retry started before this teardown would keep acting through an
        # entity whose viewer counters and client are about to be reset, so it
        # is dropped here. The retry scheduled below (if the stream is still
        # held) is the only one allowed to outlive the entity.
        self._cancel_pending_cleanup_retry()
        self._active_mjpeg_streams = 0
        self._transient_viewers = 0
        self._native_stream_active = False
        await self._disable_stream()
        if self._stream_enabled:
            # Another client is still watching: do not cut their feed, but
            # keep retrying from a task that outlives this entity so the
            # stream is not left enabled forever once they leave.
            self._schedule_cleanup_retry()
            return
        # The shared printer video is a per-config-entry singleton, so "it is
        # off" means the entry no longer owes a release whoever paid it — this
        # entity, a retry it inherited the debt from, or a sibling camera entity
        # of the same entry. Clearing here is what stops a release that this
        # teardown actually paid from being handed to the next entity of the
        # entry, which would then re-disable a stream nobody has enabled.
        self._clear_pending_video_release()

    def _schedule_cleanup_retry(self) -> None:
        """Start the shared-stream release retry if one is not running."""
        if self._cleanup_retry_task is not None:
            return
        # async_create_task() only keeps a weak reference to the task, so this
        # deliberately long-lived (~10 minute) fire-and-forget retry can be
        # garbage collected mid-flight and warn at shutdown. Background tasks
        # are held by hass for their whole lifetime.
        self._cleanup_retry_task = self.hass.async_create_background_task(
            self._async_cleanup_retry(),
            f"elegoo_video_cleanup_{self.entity_id}",
        )

    def _cancel_pending_cleanup_retry(self) -> None:
        """Drop a retry task this entity started earlier."""
        task = self._cleanup_retry_task
        self._cleanup_retry_task = None
        if task is not None and not task.done():
            task.cancel()

    def _config_entry_id(self) -> str | None:
        """Return this entity's config entry id, or None when detached."""
        entry_id = getattr(self._config_entry(), "entry_id", None)
        return entry_id if isinstance(entry_id, str) else None

    def _config_entry_removed(self) -> bool:
        """
        Report whether nothing can hand this release a live client again.

        Core drops the entry from ``hass.config_entries`` on removal (before
        calling the removal hook), while a plain reload keeps it registered and
        only clears its runtime data — so a missing entry is terminal, and a
        present one means a reload may still bring a fresh connected client.
        An entity with no resolvable entry has nothing to wait for either.
        """
        entry_id = self._config_entry_id()
        if entry_id is None:
            return True
        entries = getattr(getattr(self, "hass", None), "config_entries", None)
        get_entry = getattr(entries, "async_get_entry", None)
        if not callable(get_entry):
            return True
        return get_entry(entry_id) is None

    def _video_release_is_unpayable(self, client: "ElegooPrinterClient | None") -> bool:
        """
        Report whether no tick and no future entity can ever pay this release.

        The release is chased for one of two reasons, and losing both at once is
        what makes chasing it pointless:

        * a config entry that is still registered — a reload can hand one of its
          camera entities a live client, and that entity can adopt the parked
          release, so only core having dropped the entry ends the chase;
        * a live client to act through — which is all an entity that never had a
          config entry has, since there is no entry to park the release on for a
          future entity to inherit.

        Unlike ``_config_entry_removed`` this deliberately keeps a
        never-attached-but-connected entity chasing: it can still pay the debt
        itself, and there is no entry whose removal could ever be observed.
        """
        if self._config_entry_id() is None:
            return client is None
        return self._config_entry_removed()

    def _park_pending_video_release(self) -> None:
        """Hand this unpaid release to the next entity of the config entry."""
        entry_id = self._config_entry_id()
        if entry_id is not None:
            _record_pending_video_release(entry_id, self.entity_id)

    def _clear_pending_video_release(self) -> None:
        """Forget the entry's pending release once it no longer owes one."""
        entry_id = self._config_entry_id()
        if entry_id is not None:
            _clear_pending_video_release(entry_id)

    def _abandon_video_release(self) -> None:
        """Stop chasing a release no live connection can ever pay."""
        self._clear_pending_video_release()
        LOGGER.warning(
            "Giving up releasing the printer video stream for %s: the config "
            "entry has been removed and there is no live printer connection "
            "left to disable it with. The printer video may stay enabled until "
            "the printer is rebooted or the integration is reloaded.",
            self.entity_id,
        )

    def _adopt_pending_video_release(self) -> None:
        """
        Take over a release a torn-down entity could not pay.

        A previous camera of this config entry left the shared video enabled
        because a foreign viewer held it, and its retry ran out of live
        connections when the integration unloaded the client. This entity was
        just built with a freshly connected client, so it finishes the job —
        through the same retry loop and therefore the exact same external /
        active-viewer guard: while another client is still watching the stream
        stays on and nothing is force-disabled.
        """
        entry_id = self._config_entry_id()
        if entry_id is None or _pending_video_release_entity(entry_id) is None:
            return
        self._schedule_cleanup_retry()

    def _current_printer_client(self) -> "ElegooPrinterClient | None":
        """
        Return a live printer client, re-resolved from the config entry.

        A teardown retry can outlive the client the entity was built with
        (unload disconnects it), so look up the current one each time
        instead of caching it; fall back to the original client when the
        entry is unavailable. Returns None when nothing is connected.
        """
        entry = self._config_entry()
        runtime = getattr(entry, "runtime_data", None)
        client = getattr(getattr(runtime, "api", None), "client", None)
        if client is None:
            client = self._printer_client
        if not getattr(client, "is_connected", False):
            return None
        return client

    def _release_still_owed(self) -> bool:
        """
        Report whether this retry still owes the printer a video release.

        Two things make a release owed: the shared video is still enabled (the
        release has not landed, whether because a foreign viewer keeps blocking
        it or because every attempt has been spent), and the config entry is
        still registered, so a future camera entity of that entry could still be
        handed a live client to pay it with. A removed entry owes nothing —
        there is nothing left to act through and nobody left to inherit the debt.
        """
        return self._stream_enabled and not self._config_entry_removed()

    def _park_unpaid_video_release(self) -> None:
        """
        Hand on the release this retry did not pay, if anyone can pay it.

        The single place the retry gives up its claim on a release it failed to
        land, so "the release did not land and the entry may come back ⇒ park it"
        holds for every unpaid exit instead of only for the one branch that used
        to notice it had no connection to act through. Nothing is parked for a
        removed entry or for a stream that is already off: the first has no
        future entity and the second is no longer a debt. The retry checks the
        entry once per tick and gives up there, so the removed-entry guard here
        only covers an entry core dropped between the last tick and an exit —
        it stays silent on purpose, because the terminal path owns the warning.
        """
        if self._release_still_owed():
            self._park_pending_video_release()

    async def _async_cleanup_retry(self) -> None:
        """
        Release the shared stream once other viewers leave.

        The release can outlive both this entity and the client it was built
        with, so every exit except one that settled the debt hands it on: as
        long as the shared video is still enabled and the config entry is still
        registered the release is parked for the next camera entity of that
        entry, whichever way the loop ended — a tick that found no live
        connection (an unload disconnected the client the retry was acting
        through), or all CLEANUP_RETRY_ATTEMPTS spent while a foreign viewer kept
        holding the stream through a connection that stayed up. Only a removed
        entry is treated as terminal, and it is checked once per tick before
        anything else can park: a printer connection that outlives its entry is
        not a reason to keep waiting, since there is nothing left to act through
        and no future entity to inherit the debt, so the retry gives up at once
        with a single warning and parks nothing.

        Parking is what keeps an exhausted wait from being a leak. The key
        survives on purpose for an entry a reload can still revive, and the
        entity that adopts it starts its own retry through a client it knows is
        connected — so the debt is chased by something that can pay it, and not
        before the guard says the printer's other viewers have left. If the entry
        is removed instead, the integration's ``async_remove_entry`` hook forgets
        the key; a leftover key is therefore never the only thing remembering the
        debt, and a teardown of its own either re-parks it or pays it.
        """
        try:
            for _ in range(CLEANUP_RETRY_ATTEMPTS):
                await asyncio.sleep(CLEANUP_RETRY_INTERVAL_SECONDS)
                if not self._stream_enabled:
                    self._clear_pending_video_release()
                    return
                client = self._current_printer_client()
                # Removal is terminal whichever way a tick finds the connection:
                # a client that outlives its entry is not a reason to keep
                # waiting, and there is nothing further down this tick that may
                # park, so checking it once here covers every path.
                if self._video_release_is_unpayable(client):
                    self._abandon_video_release()
                    return
                if client is None:
                    # Unload disconnected the client; a reload will not hand it
                    # back, so leave the release for the next entity instead of
                    # retrying against a dead connection.
                    self._park_unpaid_video_release()
                    continue
                self._printer_client = client
                if self._has_external_video_viewers():
                    continue
                await self._disable_stream()
                if not self._stream_enabled:
                    self._clear_pending_video_release()
                    return
            # Out of attempts with the release unpaid (something kept blocking or
            # keeping the stream): hand it on rather than ending here with the
            # printer still enabled and nobody watching for the viewers to leave.
            self._park_unpaid_video_release()
        finally:
            task = asyncio.current_task()
            # Only clear the slot when this task still owns it: teardown can
            # cancel us and immediately schedule the next retry, and a retiring
            # task must not drop the task its replacement just stored.
            if self._cleanup_retry_task is task:
                self._cleanup_retry_task = None
            # A cancellation deliberately parks nothing: the only canceller is
            # _cleanup_video_lifecycle, which pays the debt itself or replaces us
            # with a retry that owns the handover. Parking here would hand on a
            # debt that replacement is still chasing.

    async def async_added_to_hass(self) -> None:
        """
        Share this entity's viewers, start the watchdog, inherit a release.

        Registration is first and entity-local: everything the watchdog and the
        adopted release decide depends on who else in the entry is serving
        viewers, so it has to be visible before either runs. The watchdog is
        entity-local; the inherited release is the config entry's business, so it
        runs through the shared retry loop.
        """
        await super().async_added_to_hass()
        self._register_video_viewers()
        self._idle_watchdog_task = asyncio.create_task(self._idle_watchdog())
        self._adopt_pending_video_release()

    async def async_will_remove_from_hass(self) -> None:
        """
        Clean up when the entity is removed from Home Assistant.

        Unregisters the entity's viewers, then cancels the idle watchdog, resets
        stream state and disables the printer video. Unregistering before the
        release is what makes a retry this teardown schedules see the entry's
        remaining live entities rather than the counters reset below — and a
        release this teardown pays itself still sees them, because the entity
        doing the paying counts its own viewers until it stops existing.
        """
        await super().async_will_remove_from_hass()
        self._unregister_video_viewers()
        await self._cleanup_video_lifecycle()


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ElegooPrinterConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Asynchronously sets up Elegoo camera entities."""
    coordinator: ElegooDataUpdateCoordinator = config_entry.runtime_data.coordinator
    printer_type = coordinator.config_entry.runtime_data.api.printer.printer_type

    if printer_type == PrinterType.FDM:
        LOGGER.debug(f"Adding {len(PRINTER_MJPEG_CAMERAS)} Camera entities")
        for camera in PRINTER_MJPEG_CAMERAS:
            async_add_entities(
                [ElegooMjpegCamera(hass, coordinator, camera)], update_before_add=True
            )
    elif printer_type == PrinterType.RESIN:
        LOGGER.debug(f"Adding {len(PRINTER_FFMPEG_CAMERAS)} Camera entities")
        for camera in PRINTER_FFMPEG_CAMERAS:
            async_add_entities(
                [ElegooStreamCamera(hass, coordinator, camera)],
                update_before_add=True,
            )


class ElegooStreamCamera(ElegooVideoStreamLifecycle, Camera):
    """Representation of a camera that streams from an Elegoo printer."""

    def __init__(
        self,
        hass: HomeAssistant,  # noqa: ARG002
        coordinator: ElegooDataUpdateCoordinator,
        description: ElegooPrinterSensorEntityDescription,
    ) -> None:
        """Initialize an Elegoo stream camera entity."""
        Camera.__init__(self)
        ElegooPrinterEntity.__init__(self, coordinator)

        self.entity_description = description
        self._printer_client: ElegooPrinterClient = (
            coordinator.config_entry.runtime_data.api.client
        )
        self._attr_name = description.name
        self._attr_unique_id = coordinator.generate_unique_id(description.key)
        self._attr_entity_registry_enabled_default = coordinator.config_entry.data.get(
            CONF_CAMERA_ENABLED, False
        )

        # RTSP transport: TCP is the default for Jupiter 2 (reliable across
        # subnets). UDP is optional for same-subnet setups (lower latency).
        # Other printers use UDP to match Lychee's behaviour.
        entry = coordinator.config_entry
        transport = entry.options.get(
            CONF_RTSP_TRANSPORT, entry.data.get(CONF_RTSP_TRANSPORT, "udp")
        )
        self._extra_ffmpeg_arguments = (
            f"-rtsp_transport {transport} -fflags nobuffer -err_detect ignore_err"
        )
        self._active_mjpeg_processes: set[ElegooCameraMjpeg] = set()
        self._init_video_lifecycle(self._printer_client)

    @cached_property
    def supported_features(self) -> CameraEntityFeature:
        """Return supported features."""
        return self._attr_supported_features

    async def handle_async_mjpeg_stream(
        self, request: web.Request
    ) -> web.StreamResponse:
        """
        Generate an HTTP MJPEG stream from the camera.

        Ref-counted: enables video on first viewer, disables on last.
        Uses ElegooCameraMjpeg for graceful SIGTERM shutdown.
        """
        mjpeg_stream: ElegooCameraMjpeg | None = None

        # Count this viewer before awaiting the enable, so a disable that is
        # running concurrently sees it and leaves the stream on (#463).
        first_viewer = not self._has_active_viewers()
        self._active_mjpeg_streams += 1
        try:
            if first_viewer or not self._stream_ready:
                await self._ensure_stream_enabled()
            else:
                await self._wait_for_video_toggle()
            stream_url = await self._get_stream_url()
            if not stream_url:
                return web.Response(
                    status=HTTPStatus.SERVICE_UNAVAILABLE,
                    reason="Stream URL not available",
                )

            ffmpeg_manager = self.hass.data[DOMAIN]
            mjpeg_stream = ElegooCameraMjpeg(ffmpeg_manager.binary)
            await mjpeg_stream.open_camera(
                stream_url, extra_cmd=self._extra_ffmpeg_arguments
            )

            self._active_mjpeg_processes.add(mjpeg_stream)
            self._last_activity = asyncio.get_running_loop().time()

            stream_reader = await mjpeg_stream.get_reader()
            return await async_aiohttp_proxy_stream(
                self.hass,
                request,
                stream_reader,
                ffmpeg_manager.ffmpeg_stream_content_type,
            )
        finally:
            self._active_mjpeg_streams = max(0, self._active_mjpeg_streams - 1)
            if mjpeg_stream is not None:
                self._active_mjpeg_processes.discard(mjpeg_stream)
                await mjpeg_stream.close(shutdown_timeout=FFMPEG_QUIT_TIMEOUT)
            # Disable stream if last viewer
            if not self._has_active_viewers():
                await self._disable_stream()

    async def stream_source(self) -> str | None:
        """
        Return the source of the stream.

        Enables video for native HA streaming. Uses idle watchdog to
        disable after NATIVE_STREAM_IDLE_TIMEOUT of no activity.
        """
        if not self._native_stream_active:
            # Claim the native stream before awaiting the enable so a
            # concurrent disable sees it (#463); give it back if the enable
            # did not take.
            self._native_stream_active = True
            try:
                await self._ensure_stream_enabled()
            except BaseException:
                self._native_stream_active = False
                raise
            if not self._stream_enabled:
                self._native_stream_active = False
                return None

        stream_url = await self._get_stream_url()
        if not stream_url:
            return None

        self._last_activity = asyncio.get_running_loop().time()
        return stream_url

    async def async_camera_image(
        self,
        width: int | None = None,  # noqa: ARG002
        height: int | None = None,  # noqa: ARG002
    ) -> bytes | None:
        """
        Return a still image from the camera.

        Treats the image grab as a transient viewer — enables video if
        needed, but only disables if no other viewers are active.

        Note: This path uses HA's async_get_image() which spawns its own
        ffmpeg process. That process does NOT get graceful SIGTERM shutdown,
        so individual image grabs may leak RTSP sessions. The _transient_viewers
        counter prevents this path from disabling an active MJPEG stream.
        """
        # Enable the stream only for the first viewer, but count this grab
        # before awaiting the enable so a concurrent disable sees it (#463).
        first_viewer = not self._has_active_viewers()
        self._transient_viewers += 1

        try:
            if first_viewer or not self._stream_ready:
                await self._ensure_stream_enabled()
            else:
                await self._wait_for_video_toggle()
            stream_url = await self._get_stream_url()
            if not stream_url:
                return None
            if isinstance(self._printer_client, Jupiter2Client):
                # FFmpeg requires RTSP input options before -i. ha-ffmpeg
                # appends extra_cmd after the input, so include them here.
                entry = self.coordinator.config_entry
                transport = entry.options.get(
                    CONF_RTSP_TRANSPORT,
                    entry.data.get(CONF_RTSP_TRANSPORT, DEFAULT_RTSP_TRANSPORT),
                )
                # Preserve fine detail for zooming without resizing the frame.
                # FFmpeg's default minimum quantizer otherwise clamps q=1 to 2.
                return await async_get_image(
                    self.hass,
                    input_source=shlex.join(
                        ["-rtsp_transport", transport, "-i", stream_url]
                    ),
                    extra_cmd="-qmin 1 -q:v 1",
                )
            return await async_get_image(self.hass, input_source=stream_url)
        except Exception as e:  # noqa: BLE001
            LOGGER.error(
                "Failed to get camera image via ffmpeg (ffmpeg may be missing): %s", e
            )
            return None
        finally:
            self._transient_viewers = max(0, self._transient_viewers - 1)
            # Only disable if no other viewers are active
            if not self._has_active_viewers():
                await self._disable_stream()

    async def async_will_remove_from_hass(self) -> None:
        """
        Clean up when the entity is removed from Home Assistant.

        Closes any in-flight MJPEG processes (camera-specific state),
        then delegates to the lifecycle for watchdog cancellation and
        stream disabling.
        """
        for proc in self._active_mjpeg_processes.copy():
            await proc.close(shutdown_timeout=FFMPEG_QUIT_TIMEOUT)
        self._active_mjpeg_processes.clear()
        await super().async_will_remove_from_hass()


class ElegooMjpegCamera(ElegooVideoStreamLifecycle, MjpegCamera):
    """Representation of an MjpegCamera."""

    # The FDM chamber camera shares its MJPEG stream with the printer's own
    # clients (e.g. the Elegoo Slicer), so keep it enabled while they watch.
    _keep_stream_for_external_viewers = True

    def __init__(
        self,
        hass: HomeAssistant,  # noqa: ARG002
        coordinator: ElegooDataUpdateCoordinator,
        description: ElegooPrinterSensorEntityDescription,
    ) -> None:
        """
        Initialize an Elegoo MJPEG camera entity.

        Arguments:
            hass: The Home Assistant instance.
            coordinator: The data update coordinator.
            description: The entity description.

        """
        # Use centralized proxy with MainboardID routing
        printer = coordinator.config_entry.runtime_data.api.printer
        if printer.proxy_enabled:
            external_ip = getattr(printer, "external_ip", None)
            proxy_ip = PrinterData.get_local_ip(printer.ip_address, external_ip)
            # Use centralized proxy on port 3031 with MainboardID as query parameter
            mjpeg_url = f"http://{proxy_ip}:{VIDEO_PORT}/video?id={printer.id}"
        elif printer.proxy_host:
            # Through a forward proxy the CC2 stream is only reachable on the
            # proxy's 8080 pass-through, so the CC1 proxy's 3031/`video` URL
            # could never be served. This mirrors the URL the CC2 client builds
            # once connected; it is a fallback either way, since
            # _update_stream_url refreshes it before the URL is ever read.
            mjpeg_url = f"http://{printer.proxy_host}:{CC2_VIDEO_PORT}{CC2_VIDEO_PATH}"
        else:
            # Direct HTTP MJPEG stream from the printer
            mjpeg_url = f"http://{printer.ip_address}:{VIDEO_PORT}/{VIDEO_ENDPOINT}"

        MjpegCamera.__init__(
            self,
            name=f"{description.name}",
            mjpeg_url=mjpeg_url,
            still_image_url=None,  # This camera does not have a separate still URL
            unique_id=coordinator.generate_unique_id(description.key),
        )

        ElegooPrinterEntity.__init__(self, coordinator)
        self.entity_description = description
        self._printer_client: ElegooPrinterClient = (
            coordinator.config_entry.runtime_data.api.client
        )
        self._init_video_lifecycle(self._printer_client)

    @staticmethod
    def _normalize_video_url(video_url: str | None) -> str | None:
        """
        Check if video_url starts with 'http://' and adds it if missing.

        Arguments:
            video_url: The video URL to normalize.

        Returns:
            Normalized video URL string, or None if invalid/empty.

        """
        if not video_url:
            return None

        video_url = video_url.strip()
        if not video_url:
            return None

        if not video_url.startswith("http://"):
            video_url = "http://" + video_url

        return video_url

    async def _update_stream_url(self) -> None:
        """
        Update the MJPEG stream URL and manage video state.

        Ref-counted like the rest of the lifecycle: the update is
        re-requested only when the video is not enabled, or when the
        video is enabled but the URL is mismatched (retries are safe
        because an already-enabled stream tolerates a subsequent enable).
        Over-capacity/disconnected printers are left untouched.

        Serialized with _disable_stream through the entry's toggle lock, like
        _ensure_stream_enabled (#463).
        """
        lock = self._video_toggle_lock()
        if (
            self._stream_enabled
            and self._mjpeg_url
            and self._stream_ready
            and not lock.locked()
        ):
            # URL already refreshed for this entity
            return
        async with lock:
            if self._stream_enabled and self._mjpeg_url and self._stream_ready:
                return
            if (not self._printer_client.is_connected) or self._is_over_capacity():
                self._mjpeg_url = None
                return
            video = await self._printer_client.get_printer_video(enable=True)
            if video.status == ElegooVideoStatus.SUCCESS:
                self._stream_enabled = True
                self._stream_ready = True
                video_url = self._normalize_video_url(video.video_url)
                self._mjpeg_url = video_url
                if not video_url:
                    LOGGER.debug(
                        "stream_source: Empty or invalid video URL from printer"
                    )
                else:
                    LOGGER.debug("stream_source: Using video url: %s", video_url)
            else:
                LOGGER.debug(
                    "stream_source: Failed to get video stream: %s", video.status
                )
                self._stream_enabled = False
                self._stream_ready = False
                self._mjpeg_url = None

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """
        Return a still image from the printer camera.

        Treats the image grab as a transient viewer — ref-counts the
        video stream per ElegooVideoStreamLifecycle: enables the stream
        on the first viewer and disables it when the last viewer
        disconnects. The base MjpegCamera image path reads a single
        frame from a short-lived HTTP connection, which closes when the
        grab completes, so no stream connection is left open afterwards.
        """
        # Enable the stream only for the first viewer, but count this grab
        # before awaiting the enable so a concurrent disable sees it (#463).
        first_viewer = not self._has_active_viewers()
        self._transient_viewers += 1
        try:
            if first_viewer or not self._stream_ready:
                await self._update_stream_url()
            else:
                await self._wait_for_video_toggle()
            if (not self._mjpeg_url) or self._is_over_capacity():
                return None
            image = await super().async_camera_image(width=width, height=height)
            if image is None:
                # The printer did not serve a frame although we believe the
                # stream is on. Whatever put the two out of step, the next
                # grab must send the enable again instead of trusting the
                # fast path (an already-enabled stream tolerates it), so a
                # desync heals on its own instead of needing a reload.
                self._stream_ready = False
            return image
        finally:
            self._transient_viewers = max(0, self._transient_viewers - 1)
            # Only disable if no other viewers are active
            if not self._has_active_viewers():
                await self._disable_stream()

    async def handle_async_mjpeg_stream(
        self, request: web.Request
    ) -> web.StreamResponse:
        """
        Generate an HTTP MJPEG stream from the camera.

        Ref-counted: enables video on first viewer, disables on last.
        """
        # Enable the stream only for the first viewer, but count this viewer
        # before awaiting the enable so a concurrent disable sees it (#463).
        first_viewer = not self._has_active_viewers()
        self._active_mjpeg_streams += 1
        self._last_activity = asyncio.get_running_loop().time()
        try:
            if first_viewer or not self._stream_ready:
                await self._update_stream_url()
            else:
                await self._wait_for_video_toggle()
            if not self._mjpeg_url or self._is_over_capacity():
                return web.Response(
                    status=HTTPStatus.SERVICE_UNAVAILABLE,
                    reason="Stream URL not available",
                )
            return await super().handle_async_mjpeg_stream(request)
        finally:
            # Disable stream if last viewer
            self._last_activity = asyncio.get_running_loop().time()
            self._active_mjpeg_streams = max(0, self._active_mjpeg_streams - 1)
            if not self._has_active_viewers():
                await self._disable_stream()

    async def stream_source(self) -> str | None:
        """
        Return the MJPEG stream source.

        Enables video for native streams (which uses the MJPEG source
        with FFmpeg), tracks the stream, and disables it after
        NATIVE_STREAM_IDLE_TIMEOUT of idle via the idle watchdog.
        """
        if not self._native_stream_active:
            # Claim the native stream before awaiting the enable so a
            # concurrent disable sees it (#463); give it back if it failed.
            self._native_stream_active = True
            try:
                await self._update_stream_url()
            except BaseException:
                self._native_stream_active = False
                raise
            if not self._mjpeg_url:
                self._native_stream_active = False
                return None
            self._last_activity = asyncio.get_running_loop().time()
        return self._mjpeg_url
