"""Utility functions for the Open Thread Border Router integration."""

import asyncio
from collections.abc import Callable, Coroutine
import dataclasses
from functools import wraps
import logging
import math
import random
from typing import TYPE_CHECKING, Any, Concatenate, cast

import aiohttp
from awesomeversion import AwesomeVersion, AwesomeVersionException
import python_otbr_api
from python_otbr_api import (
    PENDING_DATASET_DELAY_TIMER,
    PENDING_DATASET_TIMEOUT,
    tlv_parser,
)
from python_otbr_api.pskc import compute_pskc
from python_otbr_api.tlv_parser import MeshcopTLVType

from homeassistant.components.homeassistant_hardware.silabs_multiprotocol_addon import (
    MultiprotocolAddonManager,
    get_multiprotocol_addon_manager,
    is_multiprotocol_url,
)
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.singleton import singleton
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .const import API_TIMEOUT, DOMAIN

if TYPE_CHECKING:
    from . import OTBRConfigEntry

_LOGGER = logging.getLogger(__name__)


DATASET_LOCK_KEY: HassKey[asyncio.Lock] = HassKey("otbr_dataset_lock")
ISSUED_TIMESTAMPS_KEY: HassKey[IssuedTimestamps] = HassKey("otbr_issued_timestamps")
ISSUED_TIMESTAMPS_STORAGE_KEY = f"{DOMAIN}.issued_timestamps"
ISSUED_TIMESTAMPS_STORAGE_VERSION = 1

# The REST API version from which the border router registers a pending
# dataset with the Thread leader instead of writing it locally
# (ot-br-posix#3582).
_LEADER_REGISTERING_API = AwesomeVersion("0.6.0")

# How long a pending dataset write can take: up to two reads within the
# API timeout, then the write, waiting for the leader's verdict for as long
# as the library allows.
_WRITE_WINDOW_S = 2 * API_TIMEOUT + PENDING_DATASET_TIMEOUT

# What IssuedTimestamps holds for one network: the newest stamp issued, until
# when it propagates, and the migration under way (target, router) if any;
# the router only until the migration is recorded.
type _Record = tuple[tuple[int, int], float, tuple[str, str | None] | None]


class IssuedTimestamps:
    """The newest timestamp this integration has issued, per source network.

    Keyed by extended PAN ID: a busy network must not raise the floor for the
    others, which would eventually exhaust their timestamps too.

    Kept on disk, not only in memory: a pending dataset takes its delay to
    reach every router on the mesh, and a restart inside that window must not
    let the next migration hand out the stamp again.

    The record also remembers until when the issued dataset is propagating.
    A newer stamp alone does not protect the mesh in that window: a second
    migration handed to a router that has not learned the first dataset yet
    supersedes it, and devices that only ever received the first one switch
    to a different network than the rest.

    It also remembers which network a migration moves to. While the window is
    open, a mesh is on its way to that network as it was when sent, so it
    counts as mid-change too: moved on or re-keyed in the meantime, it would
    strand what arrives. And through which router, until the migration is
    recorded: a write the router never answered may have landed, and that
    router later found on that network settles it.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the record."""
        self._store = Store[dict[str, dict[str, Any]]](
            hass,
            ISSUED_TIMESTAMPS_STORAGE_VERSION,
            ISSUED_TIMESTAMPS_STORAGE_KEY,
            # This file exists to survive an ill-timed restart; the same
            # restart must not be able to truncate an in-place rewrite.
            atomic_writes=True,
        )
        self._issued: dict[str, tuple[int, int]] = {}
        self._until: dict[str, float] = {}
        self._migration: dict[str, tuple[str, str | None]] = {}

    async def async_load(self) -> None:
        """Load what was issued before the last restart."""
        if data := await self._store.async_load():
            for xpan, record in data.items():
                seconds, ticks = record["timestamp"]
                self._issued[xpan] = (seconds, ticks)
                self._until[xpan] = record["until"]
                if target := record.get("target"):
                    self._migration[xpan] = (target, record.get("router"))

    def get(self, extended_pan_id: str) -> tuple[int, int]:
        """Return the newest timestamp issued for a network."""
        return self._issued.get(extended_pan_id, (0, 0))

    def seconds_propagating(self, extended_pan_id: str) -> int:
        """Return how long the dataset issued for a network keeps propagating.

        Zero once its delay has expired, or when nothing was issued.
        """
        remaining = self._until.get(extended_pan_id, 0) - dt_util.utcnow().timestamp()
        return max(0, math.ceil(remaining))

    def seconds_in_flight(self, extended_pan_id: str) -> int:
        """Return how long a network stays mid-change.

        For as long as a dataset issued for it keeps propagating, or a mesh
        sent onto it from another network keeps counting down to arrive. A
        write that moves the network's mesh in the meantime -- a migration, a
        key rotation, a channel change -- leaves part of it behind.
        """
        arriving = (
            self.seconds_propagating(source)
            for source, (target, _) in self._migration.items()
            if target == extended_pan_id
        )
        return max(self.seconds_propagating(extended_pan_id), *arriving, 0)

    def record(self, extended_pan_id: str) -> _Record | None:
        """Return what is recorded for a network, to hand to async_restore."""
        if extended_pan_id not in self._issued:
            return None
        return (
            self._issued[extended_pan_id],
            self._until[extended_pan_id],
            self._migration.get(extended_pan_id),
        )

    def migration_source(
        self, target_extended_pan_id: str, router_entry_id: str
    ) -> str | None:
        """Return the network an unrecorded migration left for this one.

        Known from the moment a migration's dataset is handed to a router
        until the migration is recorded; in between, that router found on the
        target says the write landed although its answer was lost. Another
        router on the target says nothing: it may have been there all along.
        """
        return next(
            (
                source
                for source, migration in self._migration.items()
                if migration == (target_extended_pan_id, router_entry_id)
            ),
            None,
        )

    async def async_confirm(self, extended_pan_id: str) -> None:
        """Forget the router of a migration now recorded.

        Its target stays: the mesh is still on its way there.
        """
        migration = self._migration.get(extended_pan_id)
        if migration is not None and migration[1] is not None:
            self._migration[extended_pan_id] = (migration[0], None)
            await self._async_save()

    async def async_set(
        self, extended_pan_id: str, timestamp: tuple[int, int], *, until: float
    ) -> None:
        """Record a timestamp about to be issued for a network.

        Written through before the caller hands the dataset to the router:
        delaying the save would reopen the window this record exists to close.

        The stamp never goes down, only the window moves: a channel change
        through a router that missed an earlier migration is stamped from
        that router's stale active dataset, and must not lower the floor the
        next migration steps above.
        """
        self._issued[extended_pan_id] = max(self.get(extended_pan_id), timestamp)
        self._until[extended_pan_id] = until
        await self._async_save()

    async def async_restore(self, extended_pan_id: str, record: _Record | None) -> None:
        """Put back what record() returned, when the issued dataset never left.

        A router that refused the write leaves no migration under way; the
        window recorded for it would only refuse every retry until it expired.
        An earlier migration still to be settled is put back with the rest,
        since the refused write may have been a retry over it.
        """
        if record is None:
            self._issued.pop(extended_pan_id, None)
            self._until.pop(extended_pan_id, None)
            self._migration.pop(extended_pan_id, None)
        else:
            stamp, until, migration = record
            self._issued[extended_pan_id] = stamp
            self._until[extended_pan_id] = until
            if migration is None:
                self._migration.pop(extended_pan_id, None)
            else:
                self._migration[extended_pan_id] = migration
        await self._async_save()

    async def async_write(
        self,
        data: OTBRData,
        extended_pan_id: str,
        timestamp: tuple[int, int],
        delay: float,
        write: Callable[[], Coroutine[Any, Any, None]],
        migration: tuple[str, str] | None = None,
    ) -> None:
        """Run a pending dataset write inside the window it opens on the mesh.

        `migration` names the network a migration moves to and the router it
        is handed to. It is kept until the migration is recorded, so one
        whose answer was lost can be finished once that router is found there.

        The record is written before the write and deliberately outlasts the
        delay: the router starts its own timer only once it accepts the
        dataset, up to _WRITE_WINDOW_S later, and a crash in between leaves
        this record as the only one. Erring long costs a late retry after
        such a crash; erring short lets the next migration overtake a mesh
        still counting down. The record is tightened to the real deadline
        once the write completes.
        """
        previous = self.record(extended_pan_id)
        if migration is not None:
            self._migration[extended_pan_id] = migration
        await self.async_set(
            extended_pan_id,
            timestamp,
            until=dt_util.utcnow().timestamp() + delay + _WRITE_WINDOW_S,
        )
        try:
            await write()
        except HomeAssistantError as err:
            cause = err.__cause__
            if isinstance(cause, python_otbr_api.PendingDatasetOutcomeUnknownError):
                # No answer from the leader: the dataset may well be propagating.
                in_flight: bool | None = True
            elif isinstance(
                cause, (python_otbr_api.OTBRError, aiohttp.ClientConnectorError)
            ):
                # A verdict from the router, the library's own refusal, or a
                # connection that never came up: nothing was written.
                in_flight = None
            else:
                # The connection dropped after the write left: ask the router.
                in_flight = await _router_holds_a_pending_dataset(data)
            if in_flight is None:
                await self.async_restore(extended_pan_id, previous)
            elif in_flight:
                # Measured from the latest moment the write can have landed.
                await self.async_set(
                    extended_pan_id,
                    timestamp,
                    until=dt_util.utcnow().timestamp() + delay,
                )
            else:
                # No pending dataset on a router that could be asked: never
                # written, or written and applied already, a short delay
                # having run out first. The window is handed back, or every
                # retry would be refused until it expired; the stamp is kept,
                # since the mesh may be running it.
                await self.async_set(
                    extended_pan_id, timestamp, until=previous[1] if previous else 0
                )
            raise
        # The router's delay timer started when it accepted the write, not
        # when the request left: a slow request would otherwise end the
        # recorded window while the mesh is still counting down.
        await self.async_set(
            extended_pan_id, timestamp, until=dt_util.utcnow().timestamp() + delay
        )

    async def _async_save(self) -> None:
        data: dict[str, dict[str, Any]] = {}
        for xpan, stamp in self._issued.items():
            record: dict[str, Any] = {
                "timestamp": list(stamp),
                "until": self._until[xpan],
            }
            if migration := self._migration.get(xpan):
                record["target"], router = migration
                if router is not None:
                    record["router"] = router
            data[xpan] = record
        await self._store.async_save(data)


@singleton(ISSUED_TIMESTAMPS_KEY, async_=True)
async def async_get_issued_timestamps(hass: HomeAssistant) -> IssuedTimestamps:
    """Return the record of issued timestamps, loading it on first use."""
    issued = IssuedTimestamps(hass)
    await issued.async_load()
    return issued


async def _router_holds_a_pending_dataset(data: OTBRData) -> bool:
    """Return whether the router has a pending dataset, assuming it does.

    Asked after a write whose outcome the connection did not report. Any
    pending dataset means one is propagating, whether or not it is the one
    that was being written. A router that cannot be asked leaves the
    question open, and the answer that protects the mesh is that there is
    one.

    So does a router that registers the dataset with the Thread leader:
    its own copy only arrives once the leader hands the dataset back to
    the mesh, so not holding one right after the write says nothing about
    whether the write landed. It is not asked.
    """
    try:
        version = await data.get_api_version()
        if version is not None and AwesomeVersion(version) >= _LEADER_REGISTERING_API:
            return True
        return await data.get_pending_dataset_tlvs() is not None
    except HomeAssistantError, AwesomeVersionException:
        return True


@callback
def async_get_dataset_lock(hass: HomeAssistant) -> asyncio.Lock:
    """Return the lock serializing dataset mutations.

    It covers every config entry, and is acquired by callers rather than by
    the OTBRData methods, so a sequence that reads the router's state and
    writes it back stays atomic: concurrent writers would otherwise work from
    state the other has already replaced, and the mesh silently ignores
    whichever pending dataset is not the newest while its writer still
    reports success.
    """
    if (lock := hass.data.get(DATASET_LOCK_KEY)) is None:
        lock = hass.data[DATASET_LOCK_KEY] = asyncio.Lock()
    return lock


INSECURE_NETWORK_KEYS = (
    # Thread web UI default
    bytes.fromhex("00112233445566778899AABBCCDDEEFF"),
)

INSECURE_PASSPHRASES = (
    # Thread web UI default
    "j01Nme",
    # Thread documentation default
    "J01NME",
)


class GetBorderAgentIdNotSupported(HomeAssistantError):
    """Raised from python_otbr_api.GetBorderAgentIdNotSupportedError."""


def compose_default_network_name(pan_id: int) -> str:
    """Generate a default network name."""
    return f"ha-thread-{pan_id:04x}"


def generate_random_pan_id() -> int:
    """Generate a random PAN ID."""
    # PAN ID is 2 bytes, 0xffff is reserved for broadcast
    return random.randint(0, 0xFFFE)


def _handle_otbr_error[**_P, _R](
    func: Callable[Concatenate[OTBRData, _P], Coroutine[Any, Any, _R]],
) -> Callable[Concatenate[OTBRData, _P], Coroutine[Any, Any, _R]]:
    """Handle OTBR errors.

    The verdicts on a pending dataset write each get their own error: the
    caller has to tell "nothing happened" from "something may have", and
    the user is told the router's reason.
    """

    @wraps(func)
    async def _func(self: OTBRData, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        try:
            return await func(self, *args, **kwargs)
        except python_otbr_api.PendingDatasetConflictError as exc:
            # A write the library refused because the mesh is already
            # mid-change. Every caller of one gets the same answer -- wait
            # the in-flight change out, do not retry -- so it is told here
            # rather than reported as a generic API failure.
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="pending_dataset_in_place",
            ) from exc
        except python_otbr_api.PendingDatasetRejectedError as exc:
            # The router is not attached, the leader refused the dataset, or
            # an earlier registration is still being answered.
            if exc.reason:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="pending_dataset_refused_reason",
                    translation_placeholders={"reason": exc.reason},
                ) from exc
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="pending_dataset_refused"
            ) from exc
        except python_otbr_api.PendingDatasetOutcomeUnknownError as exc:
            # The leader did not answer in time, so the write may have landed.
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="pending_dataset_unanswered"
            ) from exc
        except (python_otbr_api.OTBRError, aiohttp.ClientError, TimeoutError) as exc:
            raise HomeAssistantError("Failed to call OTBR API") from exc

    return _func


@dataclasses.dataclass
class OTBRData:
    """Container for OTBR data."""

    url: str
    api: python_otbr_api.OTBR
    entry_id: str

    @_handle_otbr_error
    async def factory_reset(self, hass: HomeAssistant) -> None:
        """Reset the router."""
        try:
            await self.api.factory_reset()
        except python_otbr_api.FactoryResetNotSupportedError:
            _LOGGER.warning(
                "OTBR does not support factory reset, attempting to delete dataset"
            )
            await self.delete_active_dataset()
        await update_unique_id(
            hass,
            hass.config_entries.async_get_entry(self.entry_id),
            await self.get_border_agent_id(),
        )

    @_handle_otbr_error
    async def get_border_agent_id(self) -> bytes:
        """Get the border agent ID or None if not supported by the router."""
        try:
            return await self.api.get_border_agent_id()
        except python_otbr_api.GetBorderAgentIdNotSupportedError as exc:
            raise GetBorderAgentIdNotSupported from exc

    @_handle_otbr_error
    async def get_api_version(self) -> str | None:
        """Get the REST API version, or None for a router that has none."""
        return await self.api.get_api_version()

    @_handle_otbr_error
    async def set_enabled(self, enabled: bool) -> None:
        """Enable or disable the router."""
        return await self.api.set_enabled(enabled)

    @_handle_otbr_error
    async def get_active_dataset(self) -> python_otbr_api.ActiveDataSet | None:
        """Get current active operational dataset, or None."""
        return await self.api.get_active_dataset()

    @_handle_otbr_error
    async def get_active_dataset_tlvs(self) -> bytes | None:
        """Get current active operational dataset in TLVS format, or None."""
        return await self.api.get_active_dataset_tlvs()

    @_handle_otbr_error
    async def get_pending_dataset_tlvs(self) -> bytes | None:
        """Get current pending operational dataset in TLVS format, or None."""
        return await self.api.get_pending_dataset_tlvs()

    @_handle_otbr_error
    async def get_pending_dataset_tlvs_with_etag(
        self,
    ) -> tuple[bytes, str | None] | None:
        """Get the pending dataset TLVs with its entity tag, or None."""
        return await self.api.get_pending_dataset_tlvs_with_etag()

    @_handle_otbr_error
    async def create_active_dataset(
        self, dataset: python_otbr_api.ActiveDataSet
    ) -> None:
        """Create an active operational dataset."""
        return await self.api.create_active_dataset(dataset)

    @_handle_otbr_error
    async def delete_active_dataset(self) -> None:
        """Delete the active operational dataset."""
        return await self.api.delete_active_dataset()

    @_handle_otbr_error
    async def set_active_dataset_tlvs(self, dataset: bytes) -> None:
        """Set current active operational dataset in TLVS format."""
        await self.api.set_active_dataset_tlvs(dataset)

    @_handle_otbr_error
    async def set_pending_dataset_tlvs(
        self, dataset: bytes, *, if_match: str | None = None
    ) -> None:
        """Set the pending operational dataset in TLVS format.

        Refused while a pending dataset is in place, unless if_match names
        the entity tag of exactly the dataset being replaced; a conditional
        replace that lost its race is reported as such, since what the
        caller asked to replace is gone rather than still propagating. A
        border router that registers the dataset with the Thread leader
        (ot-br-posix#3582) can also reject it, or report no verdict; the
        wrapper names each.
        """
        try:
            await self.api.set_pending_dataset_tlvs(dataset, if_match=if_match)
        except python_otbr_api.PendingDatasetConflictError as exc:
            if if_match is None:
                raise
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="pending_dataset_changed",
            ) from exc

    async def set_channel(
        self,
        hass: HomeAssistant,
        channel: int,
        delay: float = PENDING_DATASET_DELAY_TIMER / 1000,
    ) -> None:
        """Change the channel with a pending dataset, recording it as propagating.

        The change reaches every router on the mesh, so it is recorded like a
        migration: a migration of the mesh is refused until the delay expires,
        and stamped above the change afterwards. Refused while a migration is
        propagating or arriving, for the same reason. The caller holds the
        dataset lock.
        """
        active = await self.get_active_dataset()
        if active is None or not active.extended_pan_id:
            # Nothing to key a record on; the library refuses the write itself.
            await self._set_channel(channel, delay)
            return
        extended_pan_id = active.extended_pan_id.lower()
        issued = await async_get_issued_timestamps(hass)
        if remaining := issued.seconds_in_flight(extended_pan_id):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="migration_in_flight",
                translation_placeholders={"remaining": str(remaining)},
            )
        # The library stamps the pending dataset one second above the active one.
        stamp = active.active_timestamp
        seconds = stamp.seconds if stamp and stamp.seconds is not None else 0
        await issued.async_write(
            self,
            extended_pan_id,
            (seconds + 1, 0),
            delay,
            lambda: self._set_channel(channel, delay),
        )

    @_handle_otbr_error
    async def _set_channel(self, channel: int, delay: float) -> None:
        await self.api.set_channel(channel, delay=int(delay * 1000))

    @_handle_otbr_error
    async def get_extended_address(self) -> bytes:
        """Get extended address (EUI-64)."""
        return await self.api.get_extended_address()

    @_handle_otbr_error
    async def get_coprocessor_version(self) -> str:
        """Get coprocessor firmware version."""
        return await self.api.get_coprocessor_version()


async def get_allowed_channel(hass: HomeAssistant, otbr_url: str) -> int | None:
    """Return the allowed channel, or None if there's no restriction."""
    if not is_multiprotocol_url(otbr_url):
        # The OTBR is not sharing the radio, no restriction
        return None

    multipan_manager: MultiprotocolAddonManager = await get_multiprotocol_addon_manager(
        hass
    )
    return multipan_manager.async_get_channel()


async def _warn_on_channel_collision(
    hass: HomeAssistant, otbrdata: OTBRData, dataset_tlvs: bytes
) -> None:
    """Warn user if OTBR and ZHA attempt to use different channels."""

    def delete_issue() -> None:
        ir.async_delete_issue(
            hass,
            DOMAIN,
            f"otbr_zha_channel_collision_{otbrdata.entry_id}",
        )

    if (allowed_channel := await get_allowed_channel(hass, otbrdata.url)) is None:
        delete_issue()
        return

    dataset = tlv_parser.parse_tlv(dataset_tlvs.hex())

    if (channel_s := dataset.get(MeshcopTLVType.CHANNEL)) is None:
        delete_issue()
        return
    channel = cast(tlv_parser.Channel, channel_s).channel

    if channel == allowed_channel:
        delete_issue()
        return

    ir.async_create_issue(
        hass,
        DOMAIN,
        f"otbr_zha_channel_collision_{otbrdata.entry_id}",
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="otbr_zha_channel_collision",
        translation_placeholders={
            "otbr_channel": str(channel),
            "zha_channel": str(allowed_channel),
        },
    )


def _warn_on_default_network_settings(
    hass: HomeAssistant, otbrdata: OTBRData, dataset_tlvs: bytes
) -> None:
    """Warn user if insecure default network settings are used."""
    dataset = tlv_parser.parse_tlv(dataset_tlvs.hex())
    insecure = False

    if (
        network_key := dataset.get(MeshcopTLVType.NETWORKKEY)
    ) is not None and network_key.data in INSECURE_NETWORK_KEYS:
        insecure = True
    if (
        not insecure
        and MeshcopTLVType.EXTPANID in dataset
        and MeshcopTLVType.NETWORKNAME in dataset
        and MeshcopTLVType.PSKC in dataset
    ):
        ext_pan_id = dataset[MeshcopTLVType.EXTPANID]
        network_name = cast(tlv_parser.NetworkName, dataset[MeshcopTLVType.NETWORKNAME])
        pskc = dataset[MeshcopTLVType.PSKC].data
        for passphrase in INSECURE_PASSPHRASES:
            if pskc == compute_pskc(ext_pan_id.data, network_name.name, passphrase):
                insecure = True
                break

    if insecure:
        ir.async_create_issue(
            hass,
            DOMAIN,
            f"insecure_thread_network_{otbrdata.entry_id}",
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="insecure_thread_network",
        )
    else:
        ir.async_delete_issue(
            hass,
            DOMAIN,
            f"insecure_thread_network_{otbrdata.entry_id}",
        )


async def update_issues(
    hass: HomeAssistant, otbrdata: OTBRData, dataset_tlvs: bytes
) -> None:
    """Raise or clear repair issues related to network settings."""
    await _warn_on_channel_collision(hass, otbrdata, dataset_tlvs)
    _warn_on_default_network_settings(hass, otbrdata, dataset_tlvs)


async def update_unique_id(
    hass: HomeAssistant, entry: OTBRConfigEntry | None, border_agent_id: bytes
) -> None:
    """Update the config entry's unique_id if not matching."""
    border_agent_id_hex = border_agent_id.hex()
    if entry and entry.source == SOURCE_USER and entry.unique_id != border_agent_id_hex:
        _LOGGER.debug(
            "Updating unique_id of entry %s from %s to %s",
            entry.entry_id,
            entry.unique_id,
            border_agent_id_hex,
        )
        hass.config_entries.async_update_entry(entry, unique_id=border_agent_id_hex)
