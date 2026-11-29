"""Test merging Thread networks through an OpenThread Border Router."""

from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
import python_otbr_api
from python_otbr_api import tlv_parser
from python_otbr_api.tlv_parser import MeshcopTLVType

from homeassistant.components.otbr.border_router_manager import OTBRBorderRouterManager
from homeassistant.components.thread import async_add_dataset, async_get_store
from homeassistant.components.thread.network_change import (
    MANAGERS_KEY,
    async_list_managed_networks,
    async_merge_network,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from . import DATASET_CH15, TEST_BORDER_AGENT_ID

XPAN_CH15 = "f642646da209b1d0"
XPAN_CH16 = "f642646da209b1c0"


@pytest.fixture
async def preferred_ch15(
    hass: HomeAssistant,
    multiprotocol_addon_manager_mock: Mock,
    otbr_config_entry_multipan: str,
) -> str:
    """Make the channel 15 network preferred; the router runs the channel 16 one."""
    await async_add_dataset(hass, "test", DATASET_CH15.hex())
    store = await async_get_store(hass)
    dataset_id = next(
        entry.id
        for entry in store.datasets.values()
        if entry.extended_pan_id.lower() == XPAN_CH15
    )
    store.preferred_dataset = dataset_id
    return dataset_id


def _manager(hass: HomeAssistant) -> OTBRBorderRouterManager:
    (manager,) = hass.data[MANAGERS_KEY]
    assert isinstance(manager, OTBRBorderRouterManager)
    return manager


async def test_list(hass: HomeAssistant, preferred_ch15: str) -> None:
    """The router is listed for the network it runs."""
    (router,) = await async_list_managed_networks(hass)

    assert router.extended_pan_id == XPAN_CH16
    assert router.name == "OpenThread Border Router"
    assert router.integration == "otbr"
    assert router.border_agent_id == TEST_BORDER_AGENT_ID.hex()


async def test_list_without_network(hass: HomeAssistant, preferred_ch15: str) -> None:
    """A router without an active dataset is not listed."""
    with patch("python_otbr_api.OTBR.get_active_dataset_tlvs", return_value=None):
        assert await async_list_managed_networks(hass) == []


async def test_list_without_border_agent_id(
    hass: HomeAssistant, preferred_ch15: str
) -> None:
    """A router that has no border agent ID is listed without one."""
    with patch(
        "python_otbr_api.OTBR.get_border_agent_id",
        side_effect=python_otbr_api.GetBorderAgentIdNotSupportedError,
    ):
        (router,) = await async_list_managed_networks(hass)

    assert router.border_agent_id is None


async def test_merge(hass: HomeAssistant, preferred_ch15: str) -> None:
    """The preferred dataset goes to the router as pending dataset."""
    with (
        patch("python_otbr_api.OTBR.get_pending_dataset_tlvs", return_value=None),
        patch(
            "python_otbr_api.OTBR.set_pending_dataset_tlvs", new_callable=AsyncMock
        ) as set_pending,
    ):
        assert await async_merge_network(hass, XPAN_CH16) == 300

    (tlvs,) = set_pending.call_args.args
    pending = tlv_parser.parse_tlv(tlvs.hex())
    assert str(pending[MeshcopTLVType.EXTPANID]).lower() == XPAN_CH15
    stamp = pending[MeshcopTLVType.ACTIVETIMESTAMP]
    assert isinstance(stamp, tlv_parser.Timestamp)
    assert stamp.seconds == 2


async def test_merge_refused_with_pending_dataset(
    hass: HomeAssistant, preferred_ch15: str
) -> None:
    """A router holding a pending dataset is not written to."""
    with (
        patch(
            "python_otbr_api.OTBR.get_pending_dataset_tlvs",
            return_value=DATASET_CH15,
        ),
        patch(
            "python_otbr_api.OTBR.set_pending_dataset_tlvs", new_callable=AsyncMock
        ) as set_pending,
        pytest.raises(HomeAssistantError) as exc_info,
    ):
        await async_merge_network(hass, XPAN_CH16)

    assert exc_info.value.translation_key == "pending_dataset_in_place"
    set_pending.assert_not_awaited()


@pytest.mark.parametrize(("pinned", "refused"), [(20, True), (15, False)])
async def test_merge_pinned_channel(
    hass: HomeAssistant,
    preferred_ch15: str,
    multiprotocol_addon_manager_mock: Mock,
    pinned: int,
    refused: bool,
) -> None:
    """A radio shared with Zigbee keeps the merge on its channel."""
    multiprotocol_addon_manager_mock.async_get_channel = Mock(return_value=pinned)
    with (
        patch("python_otbr_api.OTBR.get_pending_dataset_tlvs", return_value=None),
        patch(
            "python_otbr_api.OTBR.set_pending_dataset_tlvs", new_callable=AsyncMock
        ) as set_pending,
    ):
        if refused:
            with pytest.raises(HomeAssistantError) as exc_info:
                await async_merge_network(hass, XPAN_CH16)
            assert exc_info.value.translation_key == "channel_conflict"
            set_pending.assert_not_awaited()
        else:
            await async_merge_network(hass, XPAN_CH16)
            set_pending.assert_awaited_once()


async def test_pinned_router_unreachable(
    hass: HomeAssistant,
    preferred_ch15: str,
    multiprotocol_addon_manager_mock: Mock,
) -> None:
    """A pinned router that cannot be asked which network it runs refuses."""
    multiprotocol_addon_manager_mock.async_get_channel = Mock(return_value=20)
    with (
        patch(
            "python_otbr_api.OTBR.get_active_dataset_tlvs",
            side_effect=python_otbr_api.OTBRError,
        ),
        pytest.raises(HomeAssistantError) as exc_info,
    ):
        await _manager(hass).async_get_pinned_channels(XPAN_CH16, 15)

    assert exc_info.value.translation_key == "pinned_router_unreachable"


async def test_pinned_router_not_loaded(
    hass: HomeAssistant,
    preferred_ch15: str,
    multiprotocol_addon_manager_mock: Mock,
) -> None:
    """A pinned router that is not loaded refuses a change off its channel."""
    multiprotocol_addon_manager_mock.async_get_channel = Mock(return_value=20)
    (entry,) = hass.config_entries.async_entries("otbr")
    assert await hass.config_entries.async_unload(entry.entry_id)

    with pytest.raises(HomeAssistantError) as exc_info:
        await _manager(hass).async_get_pinned_channels(XPAN_CH16, 15)
    assert exc_info.value.translation_key == "pinned_router_not_loaded"

    # A change onto the channel it keeps is no obstacle.
    assert await _manager(hass).async_get_pinned_channels(XPAN_CH16, 20) == set()


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (python_otbr_api.PendingDatasetOutcomeUnknownError, "change_outcome_unknown"),
        (python_otbr_api.PendingDatasetRejectedError("rejected by leader"), None),
    ],
)
async def test_merge_write_fails(
    hass: HomeAssistant,
    preferred_ch15: str,
    error: Any,
    key: str | None,
) -> None:
    """A write that may have landed is unknown; a rejection is the router's error."""
    with (
        patch("python_otbr_api.OTBR.get_pending_dataset_tlvs", return_value=None),
        patch("python_otbr_api.OTBR.set_pending_dataset_tlvs", side_effect=error),
        pytest.raises(HomeAssistantError) as exc_info,
    ):
        await async_merge_network(hass, XPAN_CH16)

    if key is None:
        assert exc_info.value.translation_key == "pending_dataset_rejected_by_leader"
    else:
        assert exc_info.value.translation_key == key


async def test_merged_refreshes_issues(
    hass: HomeAssistant, preferred_ch15: str
) -> None:
    """The router's repair issues are judged against the dataset it runs next."""
    with patch(
        "homeassistant.components.otbr.border_router_manager.update_issues"
    ) as update_issues:
        await _manager(hass).async_network_changed(DATASET_CH15, {XPAN_CH16})

    update_issues.assert_awaited_once()
    assert update_issues.call_args.args[2] == DATASET_CH15


async def test_other_networks_keep_their_issues(
    hass: HomeAssistant, preferred_ch15: str
) -> None:
    """A router on a network that did not change keeps its repair issues."""
    with patch(
        "homeassistant.components.otbr.border_router_manager.update_issues"
    ) as update_issues:
        await _manager(hass).async_network_changed(DATASET_CH15, {XPAN_CH15})

    update_issues.assert_not_awaited()


async def test_unload_lists_no_router(hass: HomeAssistant, preferred_ch15: str) -> None:
    """Unloading the entry takes its router off the list; the manager stays."""
    (entry,) = hass.config_entries.async_entries("otbr")
    assert await hass.config_entries.async_unload(entry.entry_id)

    assert await async_list_managed_networks(hass) == []
    assert isinstance(_manager(hass), OTBRBorderRouterManager)
