"""Serialisation of pending dataset writes to Thread border routers.

Shared by the integrations that write them: a write through one border router,
or another integration's, waits for the one under way.
"""

import asyncio
from collections.abc import Callable, Coroutine
from datetime import datetime
import logging
from typing import Any

from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# A border router that cannot be read back is tried this often, this far apart.
READ_BACK_TRIES = 5
READ_BACK_RETRY_S = 60

DATASET_LOCK_KEY: HassKey[asyncio.Lock] = HassKey(f"{DOMAIN}_dataset_lock")


@callback
def async_get_dataset_lock(hass: HomeAssistant) -> asyncio.Lock:
    """Return the lock serializing dataset writes across all border routers.

    Callers hold it across their read and write.
    """
    if (lock := hass.data.get(DATASET_LOCK_KEY)) is None:
        lock = hass.data[DATASET_LOCK_KEY] = asyncio.Lock()
    return lock


async def async_run_dataset_change[_R](
    hass: HomeAssistant, change: Callable[[], Coroutine[Any, Any, _R]]
) -> _R:
    """Run a dataset change to its end, whatever becomes of its caller.

    In a task of its own, which callers such as websocket commands await
    shielded, so cancelling them leaves it running. Stopping Home Assistant
    waits for it at most for its shutdown stage, 20 s. The change takes the
    dataset lock itself.
    """
    task = hass.async_create_task(change(), "thread dataset change", eager_start=True)
    if not task.done():

        async def finish() -> None:
            await asyncio.wait([task])

        # Running tasks are only cancelled once Home Assistant stops, never
        # waited for.
        remove = hass.async_add_shutdown_job(HassJob(finish))
        task.add_done_callback(lambda _: remove())
    return await asyncio.shield(task)


@callback
def async_read_back_later(
    hass: HomeAssistant,
    read_back: Callable[[], Coroutine[Any, Any, bool]],
    delay: float,
    name: str,
) -> CALLBACK_TYPE:
    """Read a border router back once a change it may have taken is through.

    read_back stores the dataset the router runs and returns whether there is
    nothing left to read back. Until then, or while it raises, it is tried
    again a few times. Return a function that calls it off, a read under way
    included.
    """
    cancel: CALLBACK_TYPE | None = None
    task: asyncio.Task[None] | None = None
    tries = 0

    async def attempt() -> None:
        nonlocal tries
        tries += 1
        try:
            if await read_back():
                return
        except HomeAssistantError as err:
            _LOGGER.debug("Could not read back %s: %s", name, err)
        if tries < READ_BACK_TRIES:
            schedule(READ_BACK_RETRY_S)

    @callback
    def run(_now: datetime) -> None:
        nonlocal task
        task = hass.async_create_background_task(attempt(), f"read back {name}")

    @callback
    def schedule(seconds: float) -> None:
        nonlocal cancel
        cancel = async_call_later(hass, seconds, run)

    @callback
    def call_off() -> None:
        if cancel is not None:
            cancel()
        if task is not None:
            task.cancel()

    schedule(delay)
    return call_off
