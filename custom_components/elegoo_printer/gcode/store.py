"""
Keep each printer's print job and its per-slot data across restarts.

Both printers forget a job the moment it ends, so a job known only in memory
is lost when Home Assistant restarts: the sensors are empty until the next
print, and a print that ends while Home Assistant is down is never read. The
clients report their job state here, and it is saved in Home Assistant's own
storage (``.storage/elegoo_printer.<entry id>.print_job``) and handed back to
the client at the next start. Only the job and the per-slot figures are
saved, never the G-code.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.helpers.storage import Store

from custom_components.elegoo_printer.const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_STORAGE_VERSION = 1
# Layer changes come every few seconds while printing; saving a little later
# writes once for several of them.
_SAVE_DELAY_SECONDS = 10
# hass.data key of the stores, one per config entry
_STORES_KEY = f"{DOMAIN}_print_job_stores"


class PrintJobStore:
    """The saved print job of one printer."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """
        Initialize for one config entry.

        Arguments:
            hass: The Home Assistant instance.
            entry_id: The printer's config entry id.

        """
        self._store: Store[dict[str, Any]] = Store(
            hass, _STORAGE_VERSION, f"{DOMAIN}.{entry_id}.print_job"
        )
        self._state: dict[str, Any] | None = None

    @classmethod
    def for_entry(cls, hass: HomeAssistant, entry_id: str) -> PrintJobStore:
        """
        Return the entry's store, the same one for every setup of the entry.

        A reload then reads back a save that is still waiting to be written,
        rather than the older copy on disk.
        """
        stores: dict[str, PrintJobStore] = hass.data.setdefault(_STORES_KEY, {})
        if entry_id not in stores:
            stores[entry_id] = cls(hass, entry_id)
        return stores[entry_id]

    @classmethod
    async def async_remove_entry(cls, hass: HomeAssistant, entry_id: str) -> None:
        """Delete the saved job of a printer that is being removed."""
        await cls.for_entry(hass, entry_id).async_remove()
        hass.data.get(_STORES_KEY, {}).pop(entry_id, None)

    async def async_load(self) -> dict[str, Any] | None:
        """Return the saved job state, or None if there is none."""
        saved = await self._store.async_load()
        self._state = saved if isinstance(saved, dict) else None
        return self._state

    def save(self, state: dict[str, Any] | None) -> None:
        """Save the client's job state, shortly, unless it is unchanged."""
        if state == self._state:
            return
        self._state = state
        self._store.async_delay_save(lambda: state or {}, _SAVE_DELAY_SECONDS)

    async def async_remove(self) -> None:
        """Delete the saved job."""
        self._state = None
        await self._store.async_remove()
