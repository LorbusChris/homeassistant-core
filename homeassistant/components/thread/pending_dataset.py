"""Bookkeeping for pending datasets written to Thread border routers.

Shared by the integrations that write them: a pending dataset sent through one
border router propagates over its whole network, so a write through another
router, or another integration's, must wait until it has.
"""

import asyncio
from collections.abc import Awaitable, Callable, Collection
import math

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.singleton import singleton
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN

DATASET_LOCK_KEY: HassKey[asyncio.Lock] = HassKey(f"{DOMAIN}_dataset_lock")
PROPAGATION_WINDOWS_KEY: HassKey[PropagationWindows] = HassKey(
    f"{DOMAIN}_propagation_windows"
)
PROPAGATION_WINDOWS_STORAGE_KEY = f"{DOMAIN}.propagation_windows"
PROPAGATION_WINDOWS_STORAGE_VERSION = 1


def _seconds_left(until: float) -> int:
    """Return the whole seconds until a deadline, zero once it has passed."""
    return max(0, math.ceil(until - dt_util.utcnow().timestamp()))


class PropagationWindows:
    """Per network, until when a pending dataset sent from here propagates.

    Kept on disk and across routers: one that has not learned a pending
    dataset yet would accept a second one superseding it.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the record."""
        self._store = Store[dict[str, float]](
            hass,
            PROPAGATION_WINDOWS_STORAGE_VERSION,
            PROPAGATION_WINDOWS_STORAGE_KEY,
            # A restart mid-write must not truncate the record.
            atomic_writes=True,
        )
        self._until: dict[str, float] = {}

    async def async_load(self) -> None:
        """Load the recorded windows."""
        if data := await self._store.async_load():
            self._until = data

    def seconds_left(self, extended_pan_id: str) -> int:
        """Return the seconds a network's window has left, zero when none is open."""
        return _seconds_left(self._until.get(extended_pan_id.lower(), 0))

    async def async_write(
        self,
        extended_pan_ids: Collection[str],
        delay: float,
        write: Callable[[], Awaitable[None]],
        *,
        write_timeout: float,
        in_flight: Callable[[HomeAssistantError], Awaitable[bool]],
    ) -> None:
        """Run a pending dataset write inside the window it opens on the networks.

        Opened before the write, wide enough to cover the write itself; then
        set to the delay from the router's answer. A failed write keeps the
        window from then on when in_flight says it may still propagate, and
        hands it back otherwise.
        """
        keys = {extended_pan_id.lower() for extended_pan_id in extended_pan_ids}
        previous = {key: self._until.get(key) for key in keys}

        async def set_until(until: dict[str, float | None]) -> None:
            for key, value in until.items():
                if value is None:
                    self._until.pop(key, None)
                else:
                    self._until[key] = value
            await self._store.async_save(self._until)

        def from_now(seconds: float) -> dict[str, float | None]:
            return dict.fromkeys(keys, dt_util.utcnow().timestamp() + seconds)

        await set_until(from_now(delay + write_timeout))
        try:
            await write()
        except HomeAssistantError as err:
            if await in_flight(err):
                # Measured from the latest moment the write can have landed.
                await set_until(from_now(delay))
            else:
                await set_until(previous)
            raise
        # Counted from the router's answer, not from the request.
        await set_until(from_now(delay))


@singleton(PROPAGATION_WINDOWS_KEY, async_=True)
async def async_get_propagation_windows(hass: HomeAssistant) -> PropagationWindows:
    """Return the propagation windows, loading them on first use."""
    windows = PropagationWindows(hass)
    await windows.async_load()
    return windows


@callback
def async_get_dataset_lock(hass: HomeAssistant) -> asyncio.Lock:
    """Return the lock serializing dataset writes across all border routers.

    Callers hold it across their read and write.
    """
    if (lock := hass.data.get(DATASET_LOCK_KEY)) is None:
        lock = hass.data[DATASET_LOCK_KEY] = asyncio.Lock()
    return lock
