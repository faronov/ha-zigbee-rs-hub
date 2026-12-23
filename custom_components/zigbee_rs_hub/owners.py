"""Which hub a device belongs to, when more than one hub lists it.

A device that moves to another hub stays listed by the one it left (its
record says `left` or goes offline). Entity unique IDs and device identifiers
do not name the hub, so in Home Assistant the device belongs to one hub at a
time: the config entry its device registry entry has. This module moves the
registry entries (the same device, the same entities with everything the user
set on them) to another hub on evidence only:

- the device joined that hub: `device_network` `joined` or `rejoined`,
  `admitted` (hub API 1.4), a Green Power device `gp/commissioned` while the
  hub's pairing window was open. `device_added` is no evidence: hubs send it
  for devices they find in their radio or in their store too;
- its hub removed it (`device_removed`) or its config entry is deleted, and
  another hub lists it;
- the user says so: a repair issue per pair of hubs asks when both list a
  device and nothing told which one has it (it joined while Home Assistant
  was down, a hub replaced by an import).

Times are never compared. A decision is stored before the registries change,
so what a crash interrupts is completed at the next start. With one hub none
of this runs and nothing is stored.
"""

from __future__ import annotations

from collections.abc import Iterable
import inspect
import logging
import time
from typing import TYPE_CHECKING, Any, TypedDict

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT, EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import (
    device_registry as dr,
    entity_platform as ep,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store

from . import const
from .const import DOMAIN

if TYPE_CHECKING:
    from .hub import ZigbeeRsHub

_LOGGER = logging.getLogger(__name__)

DATA_OWNERS = f"{DOMAIN}_owners"
STORAGE_KEY = f"{DOMAIN}.device_owners"
STORAGE_VERSION = 1
ISSUE_TWO_HUBS = "two_hubs"
# How long a removed device can still come back on another hub as itself.
_REMOVED_KEPT = 30 * 86400.0
GROUP_DEVICES = "grp:"
# Devices named in an issue at most.
_LIST_MAX = 20

# HA 2026.8 gave each device registry entry one config entry; before, the
# hubs that listed a device shared its entry.
_ONE_ENTRY_DEVICES = (
    "new_config_entry_id" in inspect.signature(dr.DeviceRegistry.async_update_device).parameters
)


def device_entry_ids(dev: dr.DeviceEntry) -> set[str]:
    """The config entries of a device (any HA version)."""
    if getattr(dev, "is_composite_device", False) or not hasattr(dev, "config_entry_id"):
        return set(dev.config_entries)
    return {dev.config_entry_id}


def find_device(
    reg: dr.DeviceRegistry, identifier: tuple[str, str], entry_id: str
) -> dr.DeviceEntry | None:
    """The entry's device with `identifier` (any HA version)."""
    if hasattr(reg, "async_get_device_by_identifier"):
        return reg.async_get_device_by_identifier(identifier, entry_id)
    dev = reg.async_get_device(identifiers={identifier})
    return dev if dev is not None and entry_id in device_entry_ids(dev) else None


@callback
def device_references(hass: HomeAssistant, device_id: str) -> list[str]:
    """The automations, scripts and scenes that name a device ID (templates too).

    One disabled in the entity registry is not loaded, so what it names is
    not known: it counts.
    """
    found = {
        ent.entity_id
        for ent in er.async_get(hass).entities.values()
        if ent.platform in ("automation", "script") and ent.disabled_by is not None
    }
    for domain in ("automation", "script", "scene"):
        for entity in getattr(hass.data.get(domain), "entities", ()):
            config = getattr(entity, "raw_config", None) or getattr(entity, "scene_config", None)
            if device_id in repr(config) or device_id in (
                getattr(entity, "referenced_devices", None) or ()
            ):
                found.add(entity.entity_id)
    return sorted(found)


def _customised(dev: dr.DeviceEntry) -> bool:
    return bool(
        dev.name_by_user
        or dev.area_id
        or dev.labels
        or dev.disabled_by is dr.DeviceEntryDisabler.USER
    )


def _of_device(unique_id: str, device_id: str) -> bool:
    return unique_id.startswith((f"{device_id}:", f"{device_id}_"))


class _Record(TypedDict):
    """Who has a device that was decided about."""

    owner: str
    # The registries were read from disk as decided: from then on a registry
    # that differs is newer than this record, not older.
    settled: bool
    # Hubs that called the device available when it was decided against them:
    # that is no news until they said otherwise.
    stale: list[str]


class _Removed(TypedDict):
    """The hub that removed a device, and when."""

    entry_id: str
    at: float


class DeviceOwners:
    """The hub of every device, across the integration's config entries."""

    def __init__(self, hass: HomeAssistant) -> None:
        """No hub yet."""
        self.hass = hass
        self._hubs: dict[str, ZigbeeRsHub] = {}
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._records: dict[str, _Record] = {}
        self._removed: dict[str, _Removed] = {}
        # Devices that joined a hub which does not list them yet.
        self._joined: dict[str, str] = {}
        # Decided moves, made one after the other by one task; devices are in
        # `_moving` until theirs is done. Each with its hub, and of two device
        # entries the one that stays. Removals that came meanwhile.
        self._queue: dict[str, tuple[str, str | None]] = {}
        self._moving: set[str] = set()
        self._working = False
        self._dropped: set[tuple[str, str]] = set()
        self._idle: list[Any] = []
        # The hub a device joined that waits for the user (two device entries).
        self._suggested: dict[str, str] = {}
        self._issues: set[str] = set()
        self._timer: CALLBACK_TYPE | None = None
        # Titles of deleted config entries, for the log.
        self._titles: dict[str, str] = {}

    # Storage

    async def async_load(self) -> None:
        """Load the decisions and complete what a crash interrupted."""
        data = await self._store.async_load() or {}
        self._records = dict(data.get("devices") or {})
        self._removed = dict(data.get("removed") or {})
        before = repr((self._records, self._removed))
        if self._records or self._removed or self.several:
            self._reconcile()
        if repr((self._records, self._removed)) != before:
            await self._async_save()
        if not self.hass.is_running:
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, self._started)

    async def _async_save(self) -> None:
        await self._store.async_save({"devices": self._records, "removed": self._removed})

    @callback
    def _save(self) -> None:
        self.hass.async_create_task(self._async_save(), f"{DOMAIN} device owners")

    @callback
    def _reconcile(self) -> None:
        """The registries as decided: each is saved on its own, 10 s or more later."""
        for device_id, rec in list(self._records.items()):
            if self._entry(rec["owner"]) is None:
                del self._records[device_id]
                continue
            devs = self._registered(device_id)
            if not devs:
                continue
            if len(devs) > 1 or len(device_entry_ids(devs[0])) > 1:
                # Two hubs have it (again: an older version ran meanwhile). A
                # merge is never repeated from here: it is decided anew.
                del self._records[device_id]
                continue
            found = device_entry_ids(devs[0]) | {
                e.config_entry_id for e in self._entities(device_id)
            }
            strangers = {e for e in found if e and e != rec["owner"]}
            if not strangers and self._linked(device_id, devs[0].id):
                rec["settled"] = True
                continue
            if rec["settled"]:
                known = [e for e in strangers if self._entry(e)]
                if len(known) == 1:
                    rec["owner"] = known[0]
            rec["settled"] = False
            self._repaired(device_id, rec["owner"])
        now = time.time()
        for device_id, gone in list(self._removed.items()):
            holders = self._holders(device_id)
            if now - gone["at"] > _REMOVED_KEPT or (holders and gone["entry_id"] not in holders):
                del self._removed[device_id]
        if not self.several:
            return
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            for dev in dr.async_entries_for_config_entry(dr.async_get(self.hass), entry.entry_id):
                for domain, device_id in dev.identifiers:
                    if (
                        domain != DOMAIN
                        or not self._tracked(device_id)
                        or device_id in self._records
                        or len(self._registered(device_id)) > 1
                        or self._holders(device_id) != {entry.entry_id}
                    ):
                        continue
                    if any(
                        e.config_entry_id != entry.entry_id for e in self._entities(device_id)
                    ) or not self._linked(device_id, dev.id):
                        self._repaired(device_id, entry.entry_id)

    @callback
    def _repaired(self, device_id: str, to: str) -> None:
        name = self._move_registry(device_id, to)
        _LOGGER.info(
            "%s (%s) belongs to %s: a move that a restart interrupted is completed",
            name,
            device_id,
            self._hub_name(to),
        )

    @callback
    def _linked(self, device_id: str, registry_id: str) -> bool:
        return all(e.device_id == registry_id for e in self._entities(device_id))

    @callback
    def _started(self, _event: Event) -> None:
        # Automations are loaded: what they refer to is known.
        for device_id in self.listed():
            self.evaluate(device_id)

    # The hubs

    @property
    def several(self) -> bool:
        """More than one hub is set up (loaded or not)."""
        return len(self.hass.config_entries.async_entries(DOMAIN)) > 1

    @callback
    def register(self, hub: ZigbeeRsHub) -> None:
        """`hub` has its snapshot: what it lists counts."""
        self._hubs[hub.entry.entry_id] = hub
        if not self.several:
            return
        # What joined it and never got into its list did not stay.
        for device_id, entry_id in list(self._joined.items()):
            if entry_id == hub.entry.entry_id and device_id not in hub.devices:
                del self._joined[device_id]
        for each in self._hubs.values():
            each.watch_green_power()

    @callback
    def unregister(self, hub: ZigbeeRsHub) -> None:
        """`hub` unloads: its devices stay its own."""
        if self._hubs.get(hub.entry.entry_id) is not hub:
            return
        del self._hubs[hub.entry.entry_id]
        self._joined = {d: e for d, e in self._joined.items() if e != hub.entry.entry_id}
        if self._hubs:
            self._look_again()
            return
        if self._timer is not None:
            self._timer()
            self._timer = None
        for ident in self._issues:
            ir.async_delete_issue(self.hass, DOMAIN, ident)
        self._issues.clear()

    # Lookups

    @callback
    def listed(self) -> list[str]:
        """The devices of every loaded hub."""
        return list({d: None for hub in self._hubs.values() for d in hub.devices})

    @staticmethod
    def _tracked(device_id: str) -> bool:
        # Group devices (`grp:0001`) are each hub's own, whatever their ID.
        return device_id.startswith(("zb:", "gp:"))

    @callback
    def unique_id(self, hub: ZigbeeRsHub, platform: str, uid: str) -> str:
        """The unique ID in Home Assistant of `hub`'s entity `uid`.

        `uid` itself, except for a group's entity while another hub has one
        with that ID (both number their groups from 1): the hub's config entry
        ID comes before it then. The entity registry decides, not the order in
        which the hubs load, and an ID once given stays.
        """
        if not uid.startswith(GROUP_DEVICES):
            return uid
        reg = er.async_get(self.hass)
        entry_id = hub.entry.entry_id
        own = f"{entry_id}_{uid}"
        if entity_id := reg.async_get_entity_id(platform, DOMAIN, uid):
            ent = reg.async_get(entity_id)
            return uid if ent is not None and ent.config_entry_id == entry_id else own
        return own if reg.async_get_entity_id(platform, DOMAIN, own) else uid

    def _entry(self, entry_id: str) -> ConfigEntry | None:
        entry = self.hass.config_entries.async_get_entry(entry_id)
        return entry if entry is not None and entry.domain == DOMAIN else None

    @callback
    def _registered(self, device_id: str) -> list[dr.DeviceEntry]:
        reg = dr.async_get(self.hass)
        identifiers = {(DOMAIN, device_id)}
        if hasattr(reg, "async_get_devices"):
            return list(reg.async_get_devices(identifiers=identifiers))
        dev = reg.async_get_device(identifiers=identifiers)
        return [dev] if dev else []

    @callback
    def _entities(self, device_id: str) -> list[er.RegistryEntry]:
        """The integration's entities of the device, whatever entry or device they are under."""
        return [
            ent
            for ent in er.async_get(self.hass).entities.values()
            if ent.platform == DOMAIN and _of_device(ent.unique_id, device_id)
        ]

    @callback
    def _holders(self, device_id: str) -> set[str]:
        """The hubs' config entries the device registry has the device under."""
        return {
            entry_id
            for dev in self._registered(device_id)
            for entry_id in device_entry_ids(dev)
            if self._entry(entry_id) is not None
        }

    @callback
    def holder(self, device_id: str) -> str | None:
        """The config entry that has the device in Home Assistant."""
        holders = self._holders(device_id)
        if len(holders) == 1:
            return next(iter(holders))
        if not holders:
            return None
        # Two (0.14.0 and older): the one with its working entities goes on.
        enabled = [e.config_entry_id for e in self._entities(device_id) if e.disabled_by is None]
        return max(sorted(holders), key=enabled.count)

    @callback
    def owns(self, hub: ZigbeeRsHub, device_id: str) -> bool:
        """Whether the device is `hub`'s in Home Assistant (nobody's while it moves)."""
        if not self._tracked(device_id):
            return True
        if device_id in self._moving:
            return False
        return not self.several or self.holder(device_id) in (None, hub.entry.entry_id)

    @callback
    def listed_elsewhere(self, hub: ZigbeeRsHub, device_id: str) -> bool:
        """Whether another loaded hub lists the device."""
        return self._tracked(device_id) and any(
            device_id in h.devices for h in self._hubs.values() if h is not hub
        )

    async def async_owner_name(self, hub: ZigbeeRsHub, device_id: str) -> str | None:
        """The other hub that has the device in the registry now, moves under way completed."""
        await self.async_settled(device_id)
        holders = self._holders(device_id) - {hub.entry.entry_id}
        if not self._tracked(device_id) or not holders:
            return None
        return self._hub_name(self.holder(device_id) or min(holders))

    @callback
    def undecided(self, hub: ZigbeeRsHub, device_id: str) -> str | None:
        """The hubs that may have the device `hub` removed, when the user has to say which."""
        gone = self._removed.get(device_id)
        if (
            gone is None
            or gone["entry_id"] != hub.entry.entry_id
            or self.holder(device_id) != hub.entry.entry_id
        ):
            return None
        return ", ".join(sorted(self.hub_labels(*sorted(self._claims(device_id))))) or None

    def _hub_name(self, entry_id: str) -> str:
        if (hub := self._hubs.get(entry_id)) is not None:
            return hub.display_name
        entry = self.hass.config_entries.async_get_entry(entry_id)
        return entry.title if entry else self._titles.get(entry_id, entry_id)

    @callback
    def hub_labels(self, *entry_ids: str) -> list[str]:
        """The hubs' names, with their addresses when the names are the same."""
        names = [self._hub_name(e) for e in entry_ids]
        if len(set(names)) == len(names):
            return names
        return [
            f"{name} ({entry.data.get(CONF_HOST)}:{entry.data.get(CONF_PORT)})"
            if (entry := self._entry(e))
            else name
            for name, e in zip(names, entry_ids, strict=True)
        ]

    @callback
    def device_name(self, device_id: str) -> str:
        """The device's name in Home Assistant, else on a hub."""
        for dev in self._registered(device_id):
            if dev.name_by_user or dev.name:
                return dev.name_by_user or dev.name or device_id
        for hub in self._hubs.values():
            if name := (hub.devices.get(device_id) or {}).get("name"):
                return str(name)
        return device_id

    @callback
    def _available(self, entry_id: str, device_id: str) -> bool:
        """The hub is connected and calls the device available."""
        hub = self._hubs.get(entry_id)
        rec = hub.devices.get(device_id) if hub is not None and hub.online else None
        return rec is not None and rec.get("available") is not False

    @callback
    def _left(self, entry_id: str, device_id: str) -> bool:
        """The hub says that the device left it."""
        hub = self._hubs.get(entry_id)
        rec = (hub.devices.get(device_id) if hub is not None else None) or {}
        return rec.get("unavailable_reason") == "left"

    # Decisions

    @callback
    def joined(self, hub: ZigbeeRsHub, device_id: str) -> None:
        """The device joined `hub`: it is that hub's as soon as the hub lists it."""
        if not self.several or not self._tracked(device_id):
            return
        self._joined[device_id] = hub.entry.entry_id
        self.evaluate(device_id)

    @callback
    def not_joined(self, hub: ZigbeeRsHub, device_id: str) -> None:
        """`hub` admitted the device but does not have it (it is full, or removed it)."""
        if self._joined.get(device_id) == hub.entry.entry_id:
            del self._joined[device_id]

    @callback
    def evaluate(self, device_id: str) -> None:
        """A hub's record of the device changed, or it joined one."""
        if not self.several or not self._tracked(device_id) or device_id in self._moving:
            return
        listed = [e for e, h in self._hubs.items() if device_id in h.devices]
        joined = self._joined.get(device_id)
        gone = self._removed.get(device_id)
        if gone is not None and gone["entry_id"] in listed:
            del self._removed[device_id]
            self._save()
            gone = None
        holders = self._holders(device_id)
        if gone is not None and listed:
            heir = joined if joined in listed else self._heir(device_id, listed)
            if not holders:
                self._bring_back(device_id, gone["entry_id"], heir or min(listed))
            elif holders == {gone["entry_id"]} and heir is not None:
                # Removed there: a restart lost that, or two hubs had it then.
                self._joined.pop(device_id, None)
                self._decide(device_id, heir)
                return
        if joined in listed:
            if len(self._registered(device_id)) > 1 and not self.hass.is_running:
                return  # what automations refer to is not known yet
            self._decide(device_id, self._joined.pop(device_id))
            if self._issues:
                self._look_again()
            return
        self._forget_stale(device_id)
        if len(holders) > 1 and self.hass.is_running:
            self._merge_split(device_id, holders)
        if self._issues or self._claims(device_id, early=True):
            self._look_again()

    @callback
    def _heir(self, device_id: str, entry_ids: list[str]) -> str | None:
        """Who of the hubs that list it gets a device its hub does not have any more.

        `None`: it is available on more than one, the user is asked. (On none:
        the first, it is as good as another.)
        """
        available = [e for e in entry_ids if self._available(e, device_id)]
        if len(entry_ids) == 1 or not available:
            return min(entry_ids)
        return available[0] if len(available) == 1 else None

    @callback
    def _merge_split(self, device_id: str, holders: set[str]) -> None:
        """0.14.0 and older gave both hubs the device: one says it left, the other has it."""
        left = [e for e in holders if self._left(e, device_id)]
        available = [e for e in holders if self._available(e, device_id)]
        if len(holders) == 2 and len(left) == 1 and len(available) == 1:
            self._decide(device_id, available[0])

    @callback
    def _keep(self, device_id: str, force: bool = False) -> str | None:
        """Which of the device's entries stays; `None`: more than one matters to the user."""
        devs = sorted(self._registered(device_id), key=lambda d: (d.created_at, d.id))
        refs = {d.id: device_references(self.hass, d.id) for d in devs}
        matter = [d for d in devs if refs[d.id] or _customised(d)]
        if len(matter) > 1 and not force:
            return None
        return min(matter or devs, key=lambda d: not refs[d.id]).id

    @callback
    def _decide(self, device_id: str, to: str) -> None:
        """The device is `to`'s: store it, then move the registry entries.

        With two device entries that both matter, the user is asked instead.
        """
        if not self._record(device_id, to):
            self._suggested[device_id] = to
            self._look_again()

    @callback
    def _record(self, device_id: str, to: str, *, ask: bool = True) -> bool:
        """Note that the device is `to`'s, and queue the move if its entries are not there.

        False: it has two device entries which both matter, and `ask`.
        """
        devs = self._registered(device_id)
        keep = self._keep(device_id, force=not ask) if len(devs) > 1 else None
        if len(devs) > 1 and keep is None:
            return False
        self._suggested.pop(device_id, None)
        others = {e for e, h in self._hubs.items() if e != to and device_id in h.devices}
        rec: _Record = {
            "owner": to,
            "settled": False,
            "stale": sorted(e for e in others if self._available(e, device_id)),
        }
        old = self._records.get(device_id)
        if self._holders(device_id) <= {to}:
            # It is there already: only what other hubs say of it is news.
            if (old is None and not others) or (
                old and (old["owner"], old["stale"]) == (to, rec["stale"])
            ):
                return True
            self._records[device_id] = rec
            self._save()
            return True
        self._records[device_id] = rec
        self._enqueue(device_id, to, keep)
        return True

    @callback
    def _forget_stale(self, device_id: str) -> None:
        """Hubs that no longer call the device available: when they do again, it is news."""
        if (rec := self._records.get(device_id)) is None:
            return
        still = [
            e
            for e in rec["stale"]
            if (hub := self._hubs.get(e)) is None or not hub.online or self._available(e, device_id)
        ]
        if still != rec["stale"]:
            rec["stale"] = still
            self._save()

    # Moves

    @callback
    def _enqueue(self, device_id: str, to: str, keep: str | None) -> None:
        self._moving.add(device_id)
        self._queue[device_id] = (to, keep)
        if not self._working:
            self._working = True
            self.hass.async_create_task(self._async_work(), f"{DOMAIN} devices move")

    async def _async_work(self) -> None:
        """Make the queued moves, and those that follow from them, one after the other."""
        try:
            while self._queue:
                moves, self._queue = self._queue, {}
                await self._async_save()
                for device_id, (to, keep) in moves.items():
                    sources = await self._async_move(device_id, to, keep)
                    self._moving.discard(device_id)
                    # May queue the device again.
                    self._moved(device_id, to, sources)
                self._wake()
        finally:
            self._working = False
            self._moving.clear()
            self._queue.clear()
            self._wake()

    @callback
    def _wake(self) -> None:
        for waiter in self._idle:
            if not waiter.done():
                waiter.set_result(None)
        self._idle.clear()

    async def async_settled(self, *device_ids: str) -> None:
        """No move of the devices is under way."""
        while not self._moving.isdisjoint(device_ids):
            waiter = self.hass.loop.create_future()
            self._idle.append(waiter)
            await waiter

    async def _async_move(self, device_id: str, to: str, keep: str | None) -> set[str] | None:
        """The device's registry entries go to entry `to`; returns whose they were."""
        sources = {e for dev in self._registered(device_id) for e in device_entry_ids(dev)}
        sources |= {e.config_entry_id for e in self._entities(device_id) if e.config_entry_id}
        sources.discard(to)
        if self._entry(to) is None:  # deleted meanwhile
            self._records.pop(device_id, None)
            return None
        try:
            # First the running entities (their states become unavailable, as at
            # an unload): the other hub's take their place.
            await self._async_stop_entities(device_id, sources)
            name = self._move_registry(device_id, to, keep)
        except Exception:
            _LOGGER.exception("Could not move %s to %s", device_id, self._hub_name(to))
            return None
        if sources:
            _LOGGER.info(
                "%s (%s) moved from %s to %s: its entities, names, areas and history go with it",
                name,
                device_id,
                ", ".join(sorted(self._hub_name(e) for e in sources)),
                self._hub_name(to),
            )
        return sources

    @callback
    def _moved(self, device_id: str, to: str, sources: set[str] | None) -> None:
        """The hubs take note of a move; then what happened to the device meanwhile."""
        for entry_id in sources or ():
            if (hub := self._hubs.get(entry_id)) is not None:
                hub.device_lost(device_id)
        hub = self._hubs.get(to)
        if sources is not None and hub is not None:
            hub.device_gained(device_id)
        dropped = (to, device_id) in self._dropped
        self._dropped = {(e, d) for e, d in self._dropped if d != device_id}
        if dropped and (hub is None or device_id not in hub.devices):
            # Removed there while it moved, whether or not that hub is loaded still.
            if not self._released(to, device_id):
                reg = dr.async_get(self.hass)
                if dev := find_device(reg, (DOMAIN, device_id), to):
                    reg.async_remove_device(dev.id)
            return
        self.evaluate(device_id)

    async def _async_stop_entities(self, device_id: str, sources: set[str]) -> None:
        entity_ids = {ent.entity_id for ent in self._entities(device_id)}
        for platform in list(ep.async_get_platforms(self.hass, DOMAIN)):
            if platform.config_entry is None or platform.config_entry.entry_id not in sources:
                continue
            for entity_id in entity_ids & set(platform.entities):
                await platform.async_remove_entity(entity_id)

    @callback
    def _move_registry(self, device_id: str, to: str, keep_id: str | None = None) -> str:
        """One device entry, entry `to`'s, with every entity of the device; returns its name."""
        devices = dr.async_get(self.hass)
        entities = er.async_get(self.hass)
        target = self.hass.config_entries.async_get_entry(to)
        enabled = target is not None and target.disabled_by is None
        devs = sorted(self._registered(device_id), key=lambda d: (d.created_at, d.id))
        if not devs:
            return device_id
        keep = next((d for d in devs if d.id == keep_id), devs[0])
        others = [d for d in devs if d.id != keep.id]
        # Entities first: HA removes those left on a device's former entry.
        for ent in self._entities(device_id):
            changes: dict[str, Any] = {}
            if ent.device_id != keep.id:
                changes["device_id"] = keep.id
            if ent.config_entry_id != to:
                changes["config_entry_id"] = to
                if enabled and ent.disabled_by is er.RegistryEntryDisabler.CONFIG_ENTRY:
                    changes["disabled_by"] = None
            if changes:
                entities.async_update_entity(ent.entity_id, **changes)
        update: dict[str, Any] = {}
        for dev in others:
            # Other integrations' entities on it.
            for ent in er.async_entries_for_device(
                entities, dev.id, include_disabled_entities=True
            ):
                entities.async_update_entity(ent.entity_id, device_id=keep.id)
            for key in ("area_id", "name_by_user"):
                if getattr(keep, key) is None and getattr(dev, key) is not None:
                    update.setdefault(key, getattr(dev, key))
            update["labels"] = update.get("labels", keep.labels) | dev.labels
            devices.async_remove_device(dev.id)
        if enabled and keep.disabled_by is dr.DeviceEntryDisabler.CONFIG_ENTRY:
            update["disabled_by"] = None
        via = next(iter(self._registered(f"hub_{to}")), None)
        update["via_device_id"] = via.id if via else None
        former = device_entry_ids(keep) - {to}
        if _ONE_ENTRY_DEVICES:
            if former:
                update["new_config_entry_id"] = to
            devices.async_update_device(keep.id, **update)
        else:
            devices.async_update_device(keep.id, add_config_entry_id=to, **update)
            for entry_id in former:
                devices.async_update_device(keep.id, remove_config_entry_id=entry_id)
        return keep.name_by_user or update.get("name_by_user") or keep.name or device_id

    # Removals

    @callback
    def released(self, hub: ZigbeeRsHub, device_id: str) -> bool:
        """`hub` removed the device (it lists it no more).

        True: its registry entries stay, they are another hub's or go to one.
        """
        if not self.several or not self._tracked(device_id):
            return False
        self.not_joined(hub, device_id)
        if device_id in self._moving:
            self._dropped.add((hub.entry.entry_id, device_id))
            return True
        return self._released(hub.entry.entry_id, device_id)

    @callback
    def _released(self, entry_id: str, device_id: str) -> bool:
        holders = self._holders(device_id)
        holder = self.holder(device_id)
        others = [e for e, h in self._hubs.items() if e != entry_id and device_id in h.devices]
        if len(holders) > 1:
            # Its device entry may stay until the user is asked: not a choice then.
            self._removed[device_id] = {"entry_id": entry_id, "at": time.time()}
            self._save()
        if holder not in (None, entry_id):
            if len(holders) > 1 and others == [holder]:
                self._decide(device_id, holder)
            else:
                self.evaluate(device_id)
            return True
        if others and (heir := self._heir(device_id, others)) is not None:
            self._decide(device_id, heir)
            return True
        # What was decided before says nothing about the hubs that are left.
        self._records.pop(device_id, None)
        self._removed[device_id] = {"entry_id": entry_id, "at": time.time()}
        self._save()
        if others:
            self._look_again()
        return bool(others)

    @callback
    def _bring_back(self, device_id: str, former: str, to: str) -> None:
        """A device removed from one hub is on another: it gets its device entry back.

        Home Assistant restores its entities, its device entry only for the
        same config entry. What is stored of the removal stays until a start
        finds the device in the registry: it is saved later than this.
        """
        if (
            not _ONE_ENTRY_DEVICES  # HA restores it for any entry
            or former == to
            or self._entry(former) is None
        ):
            return
        # Created again for the former entry it is the deleted one: its ID,
        # name, area and labels.
        dr.async_get(self.hass).async_get_or_create(
            config_entry_id=former, identifiers={(DOMAIN, device_id)}, name=device_id
        )
        name = self._move_registry(device_id, to)
        _LOGGER.info(
            "%s (%s), removed from %s before, is on %s now: it keeps its names, areas and history",
            name,
            device_id,
            self._hub_name(former),
            self._hub_name(to),
        )

    async def async_entry_deleted(self, entry: ConfigEntry) -> None:
        """A hub's config entry is deleted: hubs that list its devices get them."""
        entry_id = entry.entry_id
        self._titles[entry_id] = entry.title
        await self.async_settled(*self._moving)
        moved = []
        for dev in dr.async_entries_for_config_entry(dr.async_get(self.hass), entry_id):
            for domain, device_id in dev.identifiers:
                others = [
                    e for e, h in self._hubs.items() if e != entry_id and device_id in h.devices
                ]
                if domain != DOMAIN or not self._tracked(device_id) or not others:
                    continue
                heir = self._heir(device_id, others)
                if heir is not None:
                    self._records[device_id] = {"owner": heir, "settled": False, "stale": []}
                else:
                    # It has to go somewhere, nobody decided: the user is asked.
                    self._records.pop(device_id, None)
                    heir = min(others)
                # Another hub's device entry that matters is not given up for
                # the one of the hub that is deleted.
                staying = [d.id for d in self._registered(device_id) if d.id != dev.id]
                keep = (self._keep(device_id) or staying[0]) if staying else None
                self._enqueue(device_id, heir, keep)
                moved.append(device_id)
        await self.async_settled(*moved)
        before = repr((self._records, self._removed))
        self._records = {d: r for d, r in self._records.items() if r["owner"] != entry_id}
        for rec in self._records.values():
            rec["stale"] = [e for e in rec["stale"] if e != entry_id]
        self._removed = {d: r for d, r in self._removed.items() if r["entry_id"] != entry_id}
        if repr((self._records, self._removed)) != before:
            await self._async_save()
        self._refresh_issues()

    # The user's choice

    @callback
    def _claims(self, device_id: str, *, early: bool = False) -> set[str]:
        """The hubs that may have the device instead of the one it is under.

        None while that one starts (`early`: these too, to look again).
        """
        if device_id in self._moving or (holder := self.holder(device_id)) is None:
            return set()
        available = {
            e
            for e, h in self._hubs.items()
            if device_id in h.devices and self._available(e, device_id)
        }
        holders = self._holders(device_id)
        if len(holders) > 1:
            return (holders | available) - {holder} if available else set()
        rec = self._records.get(device_id)
        if rec is not None and rec["owner"] != holder:
            rec = None
        entry = self._entry(holder)
        if (rec is not None and holder in available) or (
            not early
            and entry is not None
            and entry.disabled_by is None
            and entry.state in (ConfigEntryState.NOT_LOADED, ConfigEntryState.SETUP_IN_PROGRESS)
        ):
            return set()
        return available - {holder} - set(rec["stale"] if rec else ())

    @callback
    def _pairs(self, device_id: str) -> list[tuple[str, str]]:
        """The pairs of hubs to ask about: the one that has it, and each that may."""
        order = [e.entry_id for e in self.hass.config_entries.async_entries(DOMAIN)]
        first = self.holder(device_id) or ""
        pairs = [sorted((first, c), key=order.index) for c in self._claims(device_id)]
        return [(a, b) for a, b in pairs]

    @callback
    def shared(self, first: str, second: str) -> list[str]:
        """The devices both hubs may have, by name."""
        found = [d for d in self.listed() if (first, second) in self._pairs(d)]
        return sorted(found, key=lambda d: (self.device_name(d).casefold(), d))

    @callback
    def removed_by(self, entry_id: str, device_ids: Iterable[str]) -> bool:
        """Whether the hub removed one of the devices: they cannot be there."""
        return any(
            (gone := self._removed.get(d)) is not None and gone["entry_id"] == entry_id
            for d in device_ids
        )

    @callback
    def suggestion(self, device_ids: list[str], first: str, second: str) -> str | None:
        """The hub that has all these devices, if something says so."""
        found = set()
        for device_id in device_ids:
            likely = self._suggested.get(device_id)
            for one, other in ((first, second), (second, first)):
                entry = self._entry(one)
                if self._available(other, device_id) and (
                    self._left(one, device_id)
                    or self.removed_by(one, [device_id])
                    or (entry and entry.disabled_by is not None)
                ):
                    likely = likely or other
            found.add(likely)
        return found.pop() if len(found) == 1 else None

    @callback
    def merged(self, device_ids: Iterable[str]) -> tuple[list[str], list[str]]:
        """What a choice costs: device entries that go (their settings), who refers to them."""
        lost: list[str] = []
        references: set[str] = set()
        areas = self._area_names()
        for device_id in device_ids:
            devs = self._registered(device_id)
            if len(devs) < 2:
                continue
            keep = self._keep(device_id, force=True)
            for dev in devs:
                if dev.id == keep:
                    continue
                refs = device_references(self.hass, dev.id)
                references.update(refs)
                if refs or _customised(dev):
                    settings = [dev.name_by_user or dev.name, areas.get(dev.area_id or "")]
                    lost.append(", ".join(str(s) for s in settings if s) or device_id)
        return lost, sorted(references)

    def _area_names(self) -> dict[str, str]:
        from homeassistant.helpers import area_registry as ar  # noqa: PLC0415

        return {a.id: a.name for a in ar.async_get(self.hass).async_list_areas()}

    async def async_choose(self, device_ids: Iterable[str], to: str) -> None:
        """The user says that these devices (none is moving) are on hub `to`."""
        for device_id in device_ids:
            self._record(device_id, to, ask=False)
        await self.async_settled(*device_ids)
        self._refresh_issues()

    @callback
    def _look_again(self) -> None:
        """Issues are updated a little later: a restart or a join settles most of it."""
        if self._timer is None:
            self._timer = async_call_later(self.hass, const.TWO_HUBS_DELAY, self._timed)

    @callback
    def _timed(self, _now: Any) -> None:
        self._timer = None
        self._refresh_issues()

    @callback
    def _refresh_issues(self) -> None:
        """One issue per pair of hubs that list the same devices."""
        pairs: dict[tuple[str, str], list[str]] = {}
        if self.several and self.hass.is_running:
            for device_id in self.listed():
                if not self._tracked(device_id):
                    continue
                if not self._claims(device_id) and self._claims(device_id, early=True):
                    self._look_again()
                for pair in self._pairs(device_id):
                    pairs.setdefault(pair, []).append(device_id)
        shown = set()
        for (first, second), device_ids in pairs.items():
            ident = f"{ISSUE_TWO_HUBS}_{first}_{second}"
            shown.add(ident)
            names = sorted(map(self.device_name, device_ids), key=str.casefold)
            lines = [f"- {n}" for n in names[:_LIST_MAX]] + ["- …"] * (len(names) > _LIST_MAX)
            hub_a, hub_b = self.hub_labels(first, second)
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                ident,
                data={"hub_a": first, "hub_b": second},
                is_fixable=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_TWO_HUBS,
                translation_placeholders={
                    "hub_a": hub_a,
                    "hub_b": hub_b,
                    "count": str(len(names)),
                    "devices": "\n".join(lines),
                },
            )
        for ident in self._issues - shown:
            ir.async_delete_issue(self.hass, DOMAIN, ident)
        self._issues = shown


@callback
def async_owners(hass: HomeAssistant) -> DeviceOwners:
    """The integration's one `DeviceOwners`."""
    if DATA_OWNERS not in hass.data:
        hass.data[DATA_OWNERS] = DeviceOwners(hass)
    return hass.data[DATA_OWNERS]


@callback
def hub_of_device(hass: HomeAssistant, device_id: str) -> tuple[ZigbeeRsHub, str] | None:
    """The loaded hub a device registry ID belongs to, and the hub's ID of the device."""
    dev = dr.async_get(hass).async_get(device_id)
    if dev is None:
        return None
    entry_ids = device_entry_ids(dev)
    found = [
        (entry.runtime_data, ident)
        for entry in hass.config_entries.async_loaded_entries(DOMAIN)
        if entry.entry_id in entry_ids
        for domain, ident in dev.identifiers
        # Hubs may share the device entry (before HA 2026.8): the one whose
        # entities it has.
        if domain == DOMAIN
        and ident in entry.runtime_data.devices
        and entry.runtime_data.owns(ident)
    ]
    # Two: a group number both hubs use, nothing says which group is meant.
    return found[0] if len(found) == 1 else None
