"""Test the pending dataset bookkeeping shared by border router integrations."""

from typing import Any

from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant.components.thread import (
    async_get_dataset_lock,
    async_get_propagation_windows,
)
from homeassistant.components.thread.pending_dataset import (
    PROPAGATION_WINDOWS_STORAGE_KEY,
    PROPAGATION_WINDOWS_STORAGE_VERSION,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

XPAN_A = "f642646da209b1c0"
XPAN_B = "1111111122222222"


async def _write_fails() -> None:
    raise HomeAssistantError("write failed")


async def test_write_opens_every_network(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """A write opens the window of every network it names, case-insensitively."""
    windows = await async_get_propagation_windows(hass)

    async def write() -> None:
        assert windows.seconds_left(XPAN_A) == 300 + 60
        assert windows.seconds_left(XPAN_B) == 300 + 60

    await windows.async_write(
        (XPAN_A.upper(), XPAN_B),
        300,
        write,
        write_timeout=60,
        in_flight=pytest.fail,
    )

    assert windows.seconds_left(XPAN_A) == 300
    assert windows.seconds_left(XPAN_B.upper()) == 300
    saved = hass_storage[PROPAGATION_WINDOWS_STORAGE_KEY]["data"]
    assert set(saved) == {XPAN_A, XPAN_B}


@pytest.mark.parametrize(("in_flight", "left"), [(True, 300), (False, 0)])
async def test_failed_write(hass: HomeAssistant, in_flight: bool, left: int) -> None:
    """A failed write keeps its windows only while it may propagate."""
    windows = await async_get_propagation_windows(hass)

    async def may_propagate(err: HomeAssistantError) -> bool:
        assert str(err) == "write failed"
        return in_flight

    with pytest.raises(HomeAssistantError, match="write failed"):
        await windows.async_write(
            (XPAN_A, XPAN_B),
            300,
            _write_fails,
            write_timeout=60,
            in_flight=may_propagate,
        )

    assert windows.seconds_left(XPAN_A) == left
    assert windows.seconds_left(XPAN_B) == left


async def test_failed_write_restores_each_window(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    """A write that sent nothing hands back each network's earlier window."""
    hass_storage[PROPAGATION_WINDOWS_STORAGE_KEY] = {
        "version": PROPAGATION_WINDOWS_STORAGE_VERSION,
        "data": {XPAN_A: dt_util.utcnow().timestamp() + 100},
    }
    windows = await async_get_propagation_windows(hass)

    async def not_sent(err: HomeAssistantError) -> bool:
        return False

    with pytest.raises(HomeAssistantError):
        await windows.async_write(
            (XPAN_A, XPAN_B),
            300,
            _write_fails,
            write_timeout=60,
            in_flight=not_sent,
        )

    assert windows.seconds_left(XPAN_A) == 100
    assert windows.seconds_left(XPAN_B) == 0
    freezer.tick(101)
    assert windows.seconds_left(XPAN_A) == 0


async def test_dataset_lock_is_shared(hass: HomeAssistant) -> None:
    """Every caller gets the same lock."""
    assert async_get_dataset_lock(hass) is async_get_dataset_lock(hass)


async def test_holds_are_kept_apart(
    hass: HomeAssistant, hass_storage: dict[str, Any], freezer: FrozenDateTimeFactory
) -> None:
    """A hold keeps writes off a network; each hold ends on its own."""
    windows = await async_get_propagation_windows(hass)

    async with windows.async_hold((XPAN_A.upper(),), 900) as extend:
        assert windows.seconds_left(XPAN_A) == 900
        # It is no pending dataset of the network.
        assert windows.pending_seconds_left(XPAN_A) == 0
        async with windows.async_hold((XPAN_A,), 100):
            assert windows.seconds_left(XPAN_A) == 900
        assert windows.seconds_left(XPAN_A) == 900

        freezer.tick(800)
        assert windows.seconds_left(XPAN_A) == 100
        await extend(900)
        assert windows.seconds_left(XPAN_A) == 900
        # Kept on disk for a restart meanwhile.
        assert len(hass_storage[PROPAGATION_WINDOWS_STORAGE_KEY]["data"]) == 1

    assert windows.seconds_left(XPAN_A) == 0
    assert hass_storage[PROPAGATION_WINDOWS_STORAGE_KEY]["data"] == {}
