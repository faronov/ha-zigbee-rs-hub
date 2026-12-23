"""A device that moves between two hubs keeps its device and entities in Home Assistant."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
import copy
from dataclasses import dataclass, field
import json
import logging
import time
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events

from custom_components.zigbee_rs_hub import async_remove_config_entry_device, const
from custom_components.zigbee_rs_hub.const import (
    CONF_DEVICE_PICTURES,
    CONF_PATH,
    DOMAIN,
    EVENT_ACTION,
    SERVICE_REINTERVIEW,
)
from custom_components.zigbee_rs_hub.device_trigger import async_get_triggers
from custom_components.zigbee_rs_hub.diagnostics import async_get_device_diagnostics
from custom_components.zigbee_rs_hub.hub import ListedElsewhere, find_device
from custom_components.zigbee_rs_hub.owners import DATA_OWNERS, async_owners, device_entry_ids
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
    label_registry as lr,
)
from homeassistant.helpers.storage import Store
from homeassistant.setup import async_setup_component

from .fake_hub import (
    ACTION_UID,
    LIGHT_DEV,
    LQI_UID,
    OCC_UID,
    REMOTE_DEV,
    SENSOR_DEV,
    TEMP_UID,
    TOKEN,
    FakeHub,
    entity,
    state,
)
from .test_init import wait_for
from .test_update import record as ota_record

SEEN_UID = f"{SENSOR_DEV}:0:last_seen"
NETWORK_ADDRESS = f"{SENSOR_DEV}_network_address"
SENSOR_UIDS = (TEMP_UID, OCC_UID, LQI_UID, SEEN_UID)
OWNERS = f"{DOMAIN}.device_owners"
# The files a restart reads: each is written on its own.
REGISTRIES = {"device": (dr, "core.device_registry"), "entity": (er, "core.entity_registry")}
LEFT = {"available": False, "unavailable_reason": "left"}
restores_removed = pytest.mark.skipif(
    not hasattr(er.DeletedRegistryEntry, "area_id"),
    reason="Home Assistant does not restore the settings of what was removed",
)


@pytest.fixture(autouse=True)
def ask_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """The repair issue without its delay."""
    monkeypatch.setattr(const, "TWO_HUBS_DELAY", 0.05, raising=False)


def registry_and_file(hass: HomeAssistant, name: str) -> tuple[Any, Store[Any]]:
    """A registry, and its file: the test's `hass` made it with one that writes nothing."""
    module, key = REGISTRIES[name]
    file = Store(
        hass, module.STORAGE_VERSION_MAJOR, key, minor_version=module.STORAGE_VERSION_MINOR
    )
    return module.async_get(hass), file


async def write_registry(hass: HomeAssistant, name: str) -> None:
    reg, file = registry_and_file(hass, name)
    await file.async_save(reg._data_to_save())


async def read_registry(hass: HomeAssistant, name: str) -> None:
    """The registry as its file has it: what was not saved is lost."""
    module = REGISTRIES[name][0]
    reg, file = registry_and_file(hass, name)
    reg._store = file
    if hasattr(reg, "_loaded_event"):
        reg._loaded_event.clear()
    listeners = ("async_setup_cleanup", "_async_setup_cleanup", "_async_setup_entity_restore")
    patches = [patch.object(module, n) for n in listeners if hasattr(module, n)]
    for p in patches:
        p.start()
    try:
        await (reg._async_load() if hasattr(reg, "_async_load") else reg.async_load())
    finally:
        for p in patches:
            p.stop()


def make_entry(hub: FakeHub, title: str) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title=title,
        unique_id=hub.coordinator_ieee,
        data={
            CONF_HOST: "127.0.0.1",
            CONF_PORT: hub.port,
            CONF_TOKEN: TOKEN,
            CONF_PATH: "/api",
        },
    )


@dataclass
class Pair:
    """Two hubs in Home Assistant; the sensor is on hub A, customised by the user."""

    hass: HomeAssistant
    a: FakeHub
    b: FakeHub
    entry_a: MockConfigEntry
    entry_b: MockConfigEntry
    model: tuple[dict[str, Any], dict[str, Any]]
    start: float
    disk: dict[str, Any]
    device_id: str = ""
    # The files as at the last `checkpoint`.
    old: dict[str, Any] = field(default_factory=dict)

    # Home Assistant

    async def set_up(self, *entries: MockConfigEntry) -> None:
        for entry in entries:
            if entry.state is ConfigEntryState.NOT_LOADED:
                await self.hass.config_entries.async_setup(entry.entry_id)
            elif entry.state is ConfigEntryState.SETUP_RETRY:
                await self.hass.config_entries.async_reload(entry.entry_id)
        await self.hass.async_block_till_done()

    async def unload(self) -> None:
        for entry in (self.entry_a, self.entry_b):
            if entry.state in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_RETRY):
                await self.hass.config_entries.async_unload(entry.entry_id)
        await self.hass.async_block_till_done()

    async def checkpoint(self) -> None:
        """All files are written: what `restart(lose=...)` falls back to."""
        for name in REGISTRIES:
            await write_registry(self.hass, name)
        await self.hass.async_block_till_done()
        self.old = copy.deepcopy(self.disk)

    async def restart(self, first: str = "a", lose: tuple[str, ...] = ()) -> None:
        """Home Assistant restarts and loads hub `first` before the other one.

        `lose`: files (`device`, `entity`, `store`) not written since the
        checkpoint, as after a crash.
        """
        await self.unload()
        for entity_id in self.hass.states.async_entity_ids():
            self.hass.states.async_remove(entity_id)
        store = async_owners(self.hass)._store
        if store._data and "store" not in lose:  # a save that was delayed
            data = store._data
            await store.async_save(data["data_func"]() if "data_func" in data else data["data"])
        for name in REGISTRIES:
            if name not in lose:
                await write_registry(self.hass, name)
        keys = {n: k for n, (_, k) in REGISTRIES.items()} | {"store": OWNERS}
        for name in lose:
            self.disk.pop(keys[name], None)
            if keys[name] in self.old:
                self.disk[keys[name]] = copy.deepcopy(self.old[keys[name]])
        for name in REGISTRIES:
            await read_registry(self.hass, name)
        del self.hass.data[DATA_OWNERS]
        await async_owners(self.hass).async_load()
        order = (self.entry_a, self.entry_b) if first == "a" else (self.entry_b, self.entry_a)
        await self.set_up(*order)
        for ent in er.async_get(self.hass).entities.values():
            # As Home Assistant does once it started.
            if not ent.disabled and self.hass.states.get(ent.entity_id) is None:
                ent.write_unavailable_state(self.hass)

    async def customise(self) -> None:
        """The user's settings of the device and its entities."""
        ents, devs = er.async_get(self.hass), dr.async_get(self.hass)
        area = ar.async_get(self.hass).async_get_or_create("Balcony")
        label = lr.async_get(self.hass).async_create("Outside")
        temp = ents.async_get(self.entity_id(TEMP_UID))
        assert temp is not None and temp.device_id is not None
        self.device_id = temp.device_id
        devs.async_update_device(
            self.device_id, name_by_user="Balcony sensor", area_id=area.id, labels={label.label_id}
        )
        ents.async_update_entity(
            temp.entity_id,
            new_entity_id="sensor.balcony",
            name="Balcony temperature",
            labels={label.label_id},
        )
        ents.async_update_entity(self.entity_id(OCC_UID), disabled_by=er.RegistryEntryDisabler.USER)
        await self.hass.async_block_till_done()

    def entity_id(self, uid: str) -> str:
        ents = er.async_get(self.hass)
        for platform in ("sensor", "binary_sensor", "event"):
            if entity_id := ents.async_get_entity_id(platform, DOMAIN, uid):
                return entity_id
        raise AssertionError(uid)

    @property
    def temperature(self) -> str | None:
        st = self.hass.states.get("sensor.balcony")
        return st.state if st else None

    def devices(self, ident: str = SENSOR_DEV) -> list[dr.DeviceEntry]:
        reg = dr.async_get(self.hass)
        found = {
            dev.id: dev
            for entry in (self.entry_a, self.entry_b)
            if (dev := find_device(reg, (DOMAIN, ident), entry.entry_id))
        }
        return list(found.values())

    def assert_on(self, entry: MockConfigEntry) -> None:
        """The one device, customised as before, is `entry`'s with all its entities."""
        (dev,) = self.devices()
        assert dev.id == self.device_id
        assert device_entry_ids(dev) == {entry.entry_id}
        assert dev.name_by_user == "Balcony sensor"
        assert dev.area_id == "balcony"
        assert dev.labels == {"outside"}
        hub_dev = find_device(
            dr.async_get(self.hass), (DOMAIN, f"hub_{entry.entry_id}"), entry.entry_id
        )
        assert hub_dev is not None and dev.via_device_id == hub_dev.id
        ents = er.async_get(self.hass)
        temp = ents.async_get("sensor.balcony")
        assert temp is not None and temp.unique_id == TEMP_UID
        assert temp.name == "Balcony temperature" and temp.labels == {"outside"}
        occupancy = ents.async_get(self.entity_id(OCC_UID))
        assert occupancy is not None and occupancy.disabled_by is er.RegistryEntryDisabler.USER
        assert self.hass.states.get(occupancy.entity_id) is None
        address = ents.async_get(self.entity_id(NETWORK_ADDRESS))
        assert address is not None
        assert address.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        for uid in (*SENSOR_UIDS, NETWORK_ADDRESS):
            ent = ents.async_get(self.entity_id(uid))
            assert ent is not None
            assert (ent.config_entry_id, ent.device_id) == (entry.entry_id, dev.id), uid

    # The hubs. Times count from the test's start (s, negative: before).

    def record(self, seen: float, **fields: Any) -> dict[str, Any]:
        rec = copy.deepcopy(self.model[0][SENSOR_DEV])
        return {**rec, "last_seen": self.start + seen, **fields}

    def put(self, hub: FakeHub, seen: float, temp: float, **fields: Any) -> None:
        """`hub` lists the sensor, last heard at `seen`."""
        hub.devices[SENSOR_DEV] = self.record(seen, **fields)
        for uid in SENSOR_UIDS:
            hub.entities[uid] = copy.deepcopy(self.model[1][uid])
        available = fields.get("available", True)
        for uid, value in (
            (TEMP_UID, temp),
            (OCC_UID, False),
            (LQI_UID, 99),
            (SEEN_UID, self.start + seen),
        ):
            hub.states[uid] = {**state(uid, value), "available": available}

    def drop(self, hub: FakeHub) -> None:
        hub.devices.pop(SENSOR_DEV, None)
        for uid in SENSOR_UIDS:
            hub.entities.pop(uid, None)
            hub.states.pop(uid, None)

    async def push_all(self, hub: FakeHub, topic: str) -> None:
        """The hub's events for the sensor's record, entities and states."""
        await hub.push("devices", {"topic": topic, "device": hub.devices[SENSOR_DEV]})
        for uid in SENSOR_UIDS:
            if topic == "device_added":
                await hub.push("entities", {"topic": "entity_added", "entity": hub.entities[uid]})
            await hub.push("entities", {"topic": "entity_state", **hub.states[uid]})
        await self.settle(hub)

    async def settle(self, hub: FakeHub) -> None:
        """What `hub` sent is handled."""
        entry = self.entry_a if hub is self.a else self.entry_b
        await wait_for(self.hass, lambda: entry.runtime_data.seq >= hub.seq)
        await self.hass.async_block_till_done()

    async def leave(self, hub: FakeHub, seen: float, temp: float = 21.4) -> None:
        self.put(hub, seen, temp, available=False, unavailable_reason="left")
        await self.push_all(hub, "device_updated")

    async def follow(self, hub: FakeHub) -> None:
        """As `settle`, for events of any subscription: a last one on `devices`."""
        await hub.push("devices", {"topic": "none"})
        await self.settle(hub)

    async def admit(self, hub: FakeHub, **fields: Any) -> None:
        """The hub's network lets the sensor in."""
        event = {
            "topic": "device_network",
            "event": "joined",
            "device": SENSOR_DEV,
            "nwk": 0x1234,
            "decision": "admitted",
            "how": "association",
            "time": time.time(),
        }
        await hub.push("network", {**event, **fields})
        await self.settle(hub)

    async def join(self, hub: FakeHub, seen: float, temp: float) -> None:
        """It joins the hub: admitted, then added (a device it lists: updated)."""
        listed = SENSOR_DEV in hub.devices
        await self.admit(hub, event="rejoined" if listed else "joined")
        self.put(hub, seen, temp)
        await self.push_all(hub, "device_updated" if listed else "device_added")

    async def hear(self, hub: FakeHub, seen: float, temp: float) -> None:
        self.put(hub, seen, temp)
        await self.push_all(hub, "device_updated")

    async def remove(self, hub: FakeHub) -> None:
        """The hub removed the sensor, as its events say."""
        for uid in SENSOR_UIDS:
            await hub.push("entities", {"topic": "entity_removed", "uid": uid})
        self.drop(hub)
        await hub.push("devices", {"topic": "device_removed", "id": SENSOR_DEV, "reason": "left"})
        await self.settle(hub)

    async def reconnect(self, hub: FakeHub) -> None:
        connections = hub.connections
        await hub.drop()
        entry = self.entry_a if hub is self.a else self.entry_b
        await wait_for(self.hass, lambda: hub.connections > connections)
        await wait_for(self.hass, lambda: entry.runtime_data.connected)
        await self.hass.async_block_till_done()

    # The repair issue

    async def issue(self) -> ir.IssueEntry | None:
        """The issue about the two hubs, once the timers ran."""
        await self.hass.async_block_till_done()
        owners = async_owners(self.hass)
        await wait_for(self.hass, lambda: getattr(owners, "_timer", None) is None)
        found = [i for i in ir.async_get(self.hass).issues.values() if "two_hubs" in i.issue_id]
        assert len(found) <= 1
        return found[0] if found else None

    async def fix(self, **choice: Any) -> dict[str, Any]:
        """Start the issue's fix flow; with `choice`, submit it: returns the next form."""
        await async_setup_component(self.hass, "repairs", {})
        manager = repairs_flow_manager(self.hass)
        issue = await self.issue()
        assert issue is not None and issue.is_fixable
        flow = await manager.async_init(DOMAIN, data={"issue_id": issue.issue_id})
        assert flow["type"] == "form" and flow["step_id"] == "hubs"
        if not choice:
            manager.async_abort(flow["flow_id"])
            return flow
        choice.setdefault("devices", default_of(flow, "devices"))
        return await manager.async_configure(flow["flow_id"], choice)

    async def choose(self, entry: MockConfigEntry) -> None:
        """The user says that every device asked about is on `entry`'s hub."""
        flow = await self.fix(hub=entry.entry_id)
        assert flow["step_id"] == "confirm", flow
        flow = await repairs_flow_manager(self.hass).async_configure(flow["flow_id"], {})
        assert flow["type"] == "create_entry"
        await self.hass.async_block_till_done()


def default_of(flow: dict[str, Any], name: str) -> Any:
    """The form field's preselected value, `None` for none."""
    key = next(k for k in flow["data_schema"].schema if k == name)
    return key.default() if callable(key.default) else None


@pytest.fixture
async def pair(hass: HomeAssistant, storage: dict[str, Any]) -> AsyncGenerator[Pair]:
    a, b = FakeHub(), FakeHub()
    b.coordinator_ieee = "00124b00aabbccdd"
    model = (copy.deepcopy(a.devices), copy.deepcopy(a.entities))
    model[1][SEEN_UID] = entity(
        SEEN_UID,
        "sensor",
        device_class="timestamp",
        category="diagnostic",
        enabled_default=False,
    )
    for hub, keep in ((a, LIGHT_DEV), (b, REMOTE_DEV)):
        hub.devices = {keep: hub.devices[keep]}
        hub.entities = {u: e for u, e in hub.entities.items() if e["device"] == keep}
        hub.states = {u: s for u, s in hub.states.items() if u in hub.entities}
    await a.start()
    await b.start()
    entries = make_entry(a, "Hub A"), make_entry(b, "Hub B")
    p = Pair(hass, a, b, *entries, model, time.time(), storage)
    p.put(a, -3600, 21.4)
    p.entry_a.add_to_hass(hass)
    await p.set_up(p.entry_a)
    await p.customise()
    p.entry_b.add_to_hass(hass)
    await p.set_up(p.entry_b)
    p.assert_on(p.entry_a)
    await p.checkpoint()
    yield p
    await p.unload()
    await a.stop()
    await b.stop()


def moves(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.INFO and "moved from" in r.msg
    ]


@pytest.mark.parametrize("noticed", [True, False], ids=["left", "leave_not_heard"])
async def test_moves_while_both_are_connected(
    pair: Pair, caplog: pytest.LogCaptureFixture, noticed: bool
) -> None:
    caplog.set_level(logging.INFO)
    if noticed:
        await pair.leave(pair.a, -100)
        assert pair.temperature == STATE_UNAVAILABLE
        pair.assert_on(pair.entry_a)  # nowhere else yet
    await pair.join(pair.b, -10, 25.5)
    pair.assert_on(pair.entry_b)
    assert pair.temperature == "25.5"
    assert len(moves(caplog)) == 1
    assert "Balcony sensor" in moves(caplog)[0]
    assert "from Hub A to Hub B" in moves(caplog)[0]

    # Values come from hub B, hub A's record changes nothing, however fresh.
    await pair.hear(pair.b, -5, 26.0)
    await pair.hear(pair.a, 30, 3.0)
    assert pair.temperature == "26.0"
    # Nor do its reconnect and its reload.
    await pair.reconnect(pair.a)
    await pair.hass.config_entries.async_reload(pair.entry_a.entry_id)
    await pair.hass.async_block_till_done()
    pair.assert_on(pair.entry_b)
    assert pair.temperature == "26.0"
    assert len(moves(caplog)) == 1
    assert "does not generate unique IDs" not in caplog.text
    assert pair.devices(LIGHT_DEV) and pair.devices(REMOTE_DEV)
    assert await pair.issue() is None


STALE = {"left": LEFT, "offline": {"available": False}, "available": {}}


@pytest.mark.parametrize("first", ["a", "b"])
@pytest.mark.parametrize("stale", list(STALE))
async def test_restart_after_the_move(pair: Pair, stale: str, first: str) -> None:
    """Whatever hub A says, whichever loads first, also while hub B is away."""
    await pair.join(pair.b, -10, 25.5)
    pair.put(pair.a, 30, 21.4, **STALE[stale])
    await pair.restart(first)
    pair.assert_on(pair.entry_b)
    assert pair.temperature == "25.5"
    port = pair.b.port
    await pair.unload()
    await pair.b.stop()
    await pair.restart(first)
    assert pair.entry_b.state is ConfigEntryState.SETUP_RETRY
    pair.assert_on(pair.entry_b)
    assert pair.temperature == STATE_UNAVAILABLE
    await pair.b.start(port)
    await pair.set_up(pair.entry_b)
    assert pair.temperature == "25.5"
    assert await pair.issue() is None


@pytest.mark.parametrize("away", ["unloaded", "unreachable"])
async def test_joined_while_the_first_hub_is_away(pair: Pair, away: str) -> None:
    """The move is stored although nobody else lists the device then."""
    port = pair.a.port
    if away == "unloaded":
        await pair.hass.config_entries.async_unload(pair.entry_a.entry_id)
    else:
        await pair.a.stop()
        await wait_for(pair.hass, lambda: not pair.entry_a.runtime_data.connected)
    await pair.join(pair.b, -300, 25.5)
    pair.assert_on(pair.entry_b)
    # Hub B is away in turn, hub A calls the device available, heard later.
    await pair.unload()
    b_port = pair.b.port
    await pair.b.stop()
    if away == "unreachable":
        await pair.a.start(port)
    pair.put(pair.a, -5, 21.4)
    await pair.restart("a")
    pair.assert_on(pair.entry_b)
    assert pair.temperature == STATE_UNAVAILABLE
    await pair.b.start(b_port)
    await pair.set_up(pair.entry_b)
    assert pair.temperature == "25.5"


async def test_back_to_a_hub_that_still_lists_it(pair: Pair) -> None:
    """That hub sends no `device_added`: `device_network` `rejoined` tells."""
    await pair.leave(pair.a, -1000)
    await pair.join(pair.b, -500, 25.5)
    pair.assert_on(pair.entry_b)
    await pair.leave(pair.b, -400, 25.5)
    pair.assert_on(pair.entry_b)
    await pair.join(pair.a, -5, 19.0)
    pair.assert_on(pair.entry_a)
    assert pair.temperature == "19.0"
    for first in ("a", "b"):
        await pair.restart(first)
        pair.assert_on(pair.entry_a)
        assert pair.temperature == "19.0"
    assert await pair.issue() is None


@pytest.mark.parametrize(
    "event",
    [
        {"decision": "denied"},
        {"event": "rejoined", "decision": "denied"},
        {"event": "announced", "decision": None},
        {"event": "left", "decision": None},
        {"device": REMOTE_DEV},
    ],
)
async def test_what_is_no_join(pair: Pair, event: dict[str, Any]) -> None:
    await pair.admit(pair.b, **event)
    pair.put(pair.b, 30, 25.5)
    await pair.push_all(pair.b, "device_updated")
    pair.assert_on(pair.entry_a)
    assert pair.temperature == "21.4"


async def test_a_join_counts_once(pair: Pair) -> None:
    """Sent again after a reconnect, or known to the snapshot already: no new join."""
    joined = {"time": time.time() - 60, "nwk": 0x2222}
    await pair.admit(pair.b, **joined)
    pair.put(pair.b, -60, 25.5)
    await pair.push_all(pair.b, "device_added")
    pair.assert_on(pair.entry_b)
    await pair.join(pair.a, -5, 19.0)
    pair.assert_on(pair.entry_a)

    await pair.reconnect(pair.b)
    # The same event with a new number.
    await pair.admit(pair.b, **joined)
    pair.assert_on(pair.entry_a)
    # Another one, numbered as before the snapshot.
    await pair.reconnect(pair.b)
    pair.b.seq -= 1
    await pair.admit(pair.b, time=time.time() - 30)
    pair.assert_on(pair.entry_a)
    assert pair.temperature == "19.0"
    # A real one.
    await pair.admit(pair.b)
    pair.assert_on(pair.entry_b)


@pytest.mark.parametrize(
    "interview",
    [
        "in_progress",  # found in the radio's memory
        "complete",  # stored records adopted
        "imported",
    ],
)
async def test_added_without_a_join_is_asked_about(pair: Pair, interview: str) -> None:
    pair.put(pair.b, 30, 25.5, interview=interview)
    for uid in (SEEN_UID, LQI_UID):  # not reported yet
        pair.b.entities.pop(uid)
        pair.b.states.pop(uid)
    await pair.b.push("devices", {"topic": "device_added", "device": pair.b.devices[SENSOR_DEV]})
    await pair.settle(pair.b)
    pair.assert_on(pair.entry_a)
    assert pair.temperature == "21.4"
    issue = await pair.issue()
    assert issue is not None
    assert issue.translation_placeholders == {
        "hub_a": "Hub A",
        "hub_b": "Hub B",
        "count": "1",
        "devices": "- Balcony sensor",
    }
    # It joins after all: nothing to ask.
    await pair.admit(pair.b)
    (dev,) = pair.devices()
    assert device_entry_ids(dev) == {pair.entry_b.entry_id}
    assert await pair.issue() is None


@pytest.mark.parametrize("first", ["a", "b"])
@pytest.mark.parametrize("stale", list(STALE))
async def test_moved_while_ha_was_down(pair: Pair, stale: str, first: str) -> None:
    """Nothing moves by itself: the user is asked."""
    pair.put(pair.a, -3600, 21.4, **STALE[stale])
    pair.put(pair.b, -10, 25.5)
    await pair.restart(first)
    pair.assert_on(pair.entry_a)
    flow = await pair.fix()
    # Only a hub that says `left` tells where it is not.
    assert default_of(flow, "hub") == (pair.entry_b.entry_id if stale == "left" else None)
    assert default_of(flow, "devices") == [SENSOR_DEV]

    await pair.choose(pair.entry_b)
    pair.assert_on(pair.entry_b)
    assert pair.temperature == "25.5"
    assert await pair.issue() is None
    assert not pair.a.calls("devices/remove") and not pair.b.calls("devices/remove")
    assert SENSOR_DEV in pair.a.devices
    for order in ("a", "b"):
        await pair.restart(order)
        pair.assert_on(pair.entry_b)
        assert await pair.issue() is None


async def test_the_user_says_that_nothing_moved(pair: Pair) -> None:
    pair.put(pair.b, -10, 25.5)
    await pair.restart()
    await pair.choose(pair.entry_a)
    pair.assert_on(pair.entry_a)
    # Hub A loses contact: hub B's old claim is no news.
    pair.put(pair.a, -3600, 21.4, available=False)
    await pair.push_all(pair.a, "device_updated")
    await pair.restart("b")
    assert await pair.issue() is None
    # It is, once hub B had said otherwise.
    pair.put(pair.b, -10, 25.5, available=False)
    await pair.push_all(pair.b, "device_updated")
    pair.put(pair.b, -1, 25.5)
    await pair.push_all(pair.b, "device_updated")
    assert await pair.issue() is not None
    pair.assert_on(pair.entry_a)


async def test_nothing_moves_by_being_heard(pair: Pair, caplog: pytest.LogCaptureFixture) -> None:
    """Two hubs report the device in turn, a minute apart."""
    caplog.set_level(logging.INFO)
    pair.put(pair.b, -900, 25.5, available=False)
    await pair.reconnect(pair.b)
    for seen in range(-840, -120, 120):
        await pair.hear(pair.b, seen, 25.5)
        pair.assert_on(pair.entry_a)
        await pair.hear(pair.a, seen + 60, 21.4)
        pair.assert_on(pair.entry_a)
    for first in ("b", "a"):
        await pair.restart(first)
        pair.assert_on(pair.entry_a)
    assert not moves(caplog)


async def test_a_hub_whose_clock_runs_ahead(pair: Pair, monkeypatch: pytest.MonkeyPatch) -> None:
    """The same time of a report does not get newer while time passes."""
    pair.put(pair.a, 25, 3.0)
    await pair.push_all(pair.a, "device_updated")
    await pair.join(pair.b, 0, 25.5)
    pair.assert_on(pair.entry_b)
    real_time = time.time
    monkeypatch.setattr(time, "time", lambda: real_time() + 40)
    pair.a.devices[SENSOR_DEV]["sw_version"] = "1.2.4"
    await pair.push_all(pair.a, "device_updated")
    pair.assert_on(pair.entry_b)
    assert pair.temperature == "25.5"


async def test_admitted_and_never_listed(pair: Pair) -> None:
    """A hub that is full admits a device and does not take it: it is not there."""
    await pair.admit(pair.b)
    pair.assert_on(pair.entry_a)
    assert pair.temperature == "21.4"
    await pair.reconnect(pair.b)
    # Listed later for another reason: that join is no evidence any more.
    pair.put(pair.b, -10, 25.5)
    await pair.push_all(pair.b, "device_added")
    pair.assert_on(pair.entry_a)
    assert await pair.issue() is not None


async def test_a_hub_that_lists_nothing_keeps_its_devices(pair: Pair) -> None:
    """A hub that withholds its records connects with an empty list."""
    await pair.leave(pair.a, -100)
    await pair.join(pair.b, -10, 25.5)
    pair.drop(pair.b)
    await pair.reconnect(pair.b)
    pair.assert_on(pair.entry_b)
    assert await pair.issue() is None
    # Hub A has it, or a restart of hub A lost that it left: asked.
    await pair.hear(pair.a, 30, 19.0)
    pair.assert_on(pair.entry_b)
    assert await pair.issue() is not None
    # The records are back.
    pair.put(pair.b, 60, 26.0)
    await pair.reconnect(pair.b)
    pair.assert_on(pair.entry_b)
    assert pair.temperature == "26.0"
    assert await pair.issue() is None


async def test_a_hub_replaced_by_an_import(pair: Pair) -> None:
    """One issue for all devices; those not chosen are asked about next."""
    pair.b.devices[LIGHT_DEV] = {**pair.a.devices[LIGHT_DEV], "interview": "imported"}
    light = {u: e for u, e in pair.a.entities.items() if e["device"] == LIGHT_DEV}
    pair.b.entities.update(copy.deepcopy(light))
    pair.b.states.update({u: copy.deepcopy(pair.a.states[u]) for u in light})
    pair.put(pair.b, 0, 25.5, interview="imported")
    await pair.reconnect(pair.b)
    issue = await pair.issue()
    assert issue is not None and issue.translation_placeholders["count"] == "2"

    flow = await pair.fix()
    assert default_of(flow, "hub") is None
    assert default_of(flow, "devices") == [SENSOR_DEV, LIGHT_DEV]  # by name
    manager = repairs_flow_manager(pair.hass)
    flow = await pair.fix(hub=pair.entry_b.entry_id, devices=[])
    assert flow["errors"] == {"devices": "no_devices"}
    flow = await manager.async_configure(
        flow["flow_id"], {"hub": pair.entry_b.entry_id, "devices": [SENSOR_DEV]}
    )
    assert flow["step_id"] == "confirm"
    placeholders = flow["description_placeholders"]
    assert (placeholders["hub"], placeholders["other"]) == ("Hub B", "Hub A")
    assert placeholders["devices"] == "- Balcony sensor"
    flow = await manager.async_configure(flow["flow_id"], {})
    pair.assert_on(pair.entry_b)
    assert device_entry_ids(pair.devices(LIGHT_DEV)[0]) == {pair.entry_a.entry_id}
    # The other one.
    assert flow["step_id"] == "hubs" and default_of(flow, "devices") == [LIGHT_DEV]
    flow = await manager.async_configure(
        flow["flow_id"], {"hub": pair.entry_a.entry_id, "devices": [LIGHT_DEV]}
    )
    flow = await manager.async_configure(flow["flow_id"], {})
    assert flow["type"] == "create_entry"
    assert device_entry_ids(pair.devices(LIGHT_DEV)[0]) == {pair.entry_a.entry_id}
    assert await pair.issue() is None
    assert not pair.a.calls("devices/remove") and not pair.b.calls("devices/remove")


GP_DEV = "gp:01234567"
GP_UID = f"{GP_DEV}:242:action"


async def test_a_green_power_switch_moves_by_pairing_only(pair: Pair) -> None:
    record = {**pair.record(0), "id": GP_DEV, "ieee": None, "src_id": 0x01234567}
    action = entity(GP_UID, "event", capabilities={"event_types": ["on", "off"]})

    async def commissioned(hub: FakeHub) -> None:
        await hub.push("gp", {"topic": "gp/commissioned", "device": record})
        await pair.follow(hub)

    async def window(hub: FakeHub, is_open: bool) -> None:
        await hub.push("gp", {"topic": "gp/commissioning", "open": is_open})

    def owner() -> set[str]:
        (dev,) = pair.devices(GP_DEV)
        return device_entry_ids(dev)

    for hub in (pair.a, pair.b):
        hub.devices[GP_DEV] = copy.deepcopy(record)
        hub.entities[GP_UID] = copy.deepcopy(action)
        await hub.push("devices", {"topic": "device_added", "device": record})
        await hub.push("entities", {"topic": "entity_added", "entity": action})
        await pair.settle(hub)
    assert owner() == {pair.entry_a.entry_id}
    # Heard by hub B, whose radio only knew it: sent as commissioned too.
    await commissioned(pair.b)
    # Both hear its presses.
    for hub in (pair.a, pair.b, pair.b, pair.a):
        await hub.push("devices", {"topic": "device_updated", "device": record})
        await pair.settle(hub)
    assert owner() == {pair.entry_a.entry_id}

    await window(pair.b, True)
    await commissioned(pair.b)
    assert owner() == {pair.entry_b.entry_id}
    action_entity = er.async_get(pair.hass).async_get(pair.entity_id(GP_UID))
    assert action_entity.config_entry_id == pair.entry_b.entry_id
    await window(pair.b, False)
    # Paired with hub A again, which lists it still; its window was open
    # before the connection.
    await commissioned(pair.a)
    assert owner() == {pair.entry_b.entry_id}
    pair.a.gp_open = True
    await pair.reconnect(pair.a)
    await commissioned(pair.a)
    assert owner() == {pair.entry_a.entry_id}


# A device that 0.14.0 gave to both hubs


async def split(pair: Pair, **stale: Any) -> dr.DeviceEntry | None:
    """0.14.0's registries: hub B's own device entry (HA 2026.8), its disabled sensors on it."""
    await pair.unload()
    devs, ents = dr.async_get(pair.hass), er.async_get(pair.hass)
    dup = devs.async_get_or_create(
        config_entry_id=pair.entry_b.entry_id, identifiers={(DOMAIN, SENSOR_DEV)}, name="Sensor"
    )
    ents.async_update_entity(
        pair.entity_id(NETWORK_ADDRESS), config_entry_id=pair.entry_b.entry_id, device_id=dup.id
    )
    pair.put(pair.a, -3600, 21.4, **stale)
    pair.put(pair.b, -10, 25.5)
    return dup if dup.id != pair.device_id else None


@pytest.mark.parametrize("first", ["a", "b"])
async def test_split_by_an_older_version(pair: Pair, first: str) -> None:
    await split(pair, **LEFT)
    order = (pair.entry_a, pair.entry_b) if first == "a" else (pair.entry_b, pair.entry_a)
    await pair.set_up(*order)
    pair.assert_on(pair.entry_b)
    assert pair.temperature == "25.5"
    assert await pair.issue() is None


async def test_split_and_both_hubs_claim_it(pair: Pair) -> None:
    await split(pair)
    await pair.set_up(pair.entry_a, pair.entry_b)
    # As before the update until the user answers.
    assert pair.temperature == "21.4"
    assert default_of(await pair.fix(), "hub") is None
    await pair.choose(pair.entry_b)
    pair.assert_on(pair.entry_b)
    assert pair.temperature == "25.5"


async def refer_to(hass: HomeAssistant, *device_ids: str) -> None:
    """Automations that name a device each, in a template only."""
    configs = [
        {
            "id": f"names_{device_id}",
            "alias": f"Names {device_id}",
            "trigger": {"platform": "event", "event_type": "never"},
            "condition": {
                "condition": "template",
                "value_template": "{{ device_attr('DEVICE', 'name') }}".replace(
                    "DEVICE", device_id
                ),
            },
            "action": [],
        }
        for device_id in device_ids
    ]
    assert await async_setup_component(hass, "automation", {"automation": configs})
    await hass.async_block_till_done()


@pytest.mark.parametrize("how", ["automation", "name", "area", "label", "disabled"])
async def test_split_and_both_entries_matter(pair: Pair, how: str) -> None:
    dup = await split(pair, **LEFT)
    if dup is None:
        pytest.skip("hubs share one device entry before Home Assistant 2026.8")
    devs = dr.async_get(pair.hass)
    if how == "automation":
        await refer_to(pair.hass, dup.id)
    else:
        changes: dict[str, dict[str, Any]] = {
            "name": {"name_by_user": "Second"},
            "area": {"area_id": "balcony"},
            "label": {"labels": {"outside"}},
            "disabled": {"disabled_by": dr.DeviceEntryDisabler.USER},
        }
        devs.async_update_device(dup.id, **changes[how])
    await pair.set_up(pair.entry_a, pair.entry_b)
    assert devs.async_get(dup.id) and devs.async_get(pair.device_id)

    # Not even a join merges them without asking.
    await pair.admit(pair.b)
    assert devs.async_get(dup.id) and devs.async_get(pair.device_id)
    assert default_of(await pair.fix(), "hub") == pair.entry_b.entry_id
    flow = await pair.fix(hub=pair.entry_b.entry_id)
    assert flow["step_id"] == "confirm_merge"
    placeholders = flow["description_placeholders"]
    assert placeholders["references"] == "-"
    if how == "automation":
        # The entry that is referred to stays.
        assert placeholders["lost"] == "- Balcony sensor, Balcony"
    elif how == "name":
        assert placeholders["lost"] == "- Second"
    flow = await repairs_flow_manager(pair.hass).async_configure(flow["flow_id"], {})
    assert flow["type"] == "create_entry"
    if how == "automation":
        assert devs.async_get(pair.device_id) is None
        pair.device_id = dup.id  # with the other one's name, area and labels
    pair.assert_on(pair.entry_b)


async def test_split_and_only_the_new_entry_matters(pair: Pair) -> None:
    dup = await split(pair, **LEFT)
    if dup is None:
        pytest.skip("hubs share one device entry before Home Assistant 2026.8")
    devs = dr.async_get(pair.hass)
    devs.async_update_device(pair.device_id, name_by_user=None, area_id=None, labels=set())
    await refer_to(pair.hass, dup.id)
    await pair.set_up(pair.entry_a, pair.entry_b)
    (dev,) = pair.devices()
    assert dev.id == dup.id and device_entry_ids(dev) == {pair.entry_b.entry_id}
    assert pair.temperature == "25.5"


# Crashes: the registries and the integration's store are written apart


@pytest.mark.parametrize("first", ["a", "b"])
@pytest.mark.parametrize(
    "lose",
    [("device",), ("entity",), ("device", "entity"), ("store",), ("store", "entity")],
    ids="-".join,
)
async def test_a_crash_during_the_move(pair: Pair, lose: tuple[str, ...], first: str) -> None:
    await pair.leave(pair.a, -100)
    await pair.join(pair.b, -10, 25.5)
    await pair.restart(first, lose=lose)
    pair.assert_on(pair.entry_b)
    assert pair.temperature == "25.5"
    assert await pair.issue() is None


@pytest.mark.parametrize("lose", [("store",), ("device", "entity")], ids="-".join)
async def test_a_crash_on_the_way_back(pair: Pair, lose: tuple[str, ...]) -> None:
    """An older decision is on disk: a registry that differs from it is newer."""
    await pair.join(pair.b, -500, 25.5)
    await pair.restart()
    await pair.checkpoint()
    await pair.leave(pair.b, -400, 25.5)
    await pair.join(pair.a, -5, 19.0)
    await pair.restart("b", lose=lose)
    pair.assert_on(pair.entry_a)
    assert pair.temperature == "19.0"


async def test_an_entity_left_behind_is_not_deleted_with_the_old_hub(pair: Pair) -> None:
    """Its hub does not send the record that would create it again."""
    hass, ents = pair.hass, er.async_get(pair.hass)
    for hub in (pair.a, pair.b):
        hub.ota = {}
    pair.a.ota = {SENSOR_DEV: ota_record(SENSOR_DEV, 0x10, 0x11)}
    await pair.restart()
    update = ents.async_get_entity_id("update", DOMAIN, f"{SENSOR_DEV}:ota")
    ents.async_update_entity(update, name="Sensor firmware")
    await pair.checkpoint()
    await pair.join(pair.b, -10, 25.5)
    pair.put(pair.a, -100, 21.4, **LEFT)
    await pair.restart("b", lose=("entity",))
    ent = ents.async_get(update)
    assert (ent.config_entry_id, ent.device_id) == (pair.entry_b.entry_id, pair.device_id)
    await hass.config_entries.async_remove(pair.entry_a.entry_id)
    await hass.async_block_till_done()
    assert ents.async_get(update).name == "Sensor firmware"


@restores_removed
async def test_a_crash_after_a_removal(pair: Pair) -> None:
    """Removed from hub A, back on hub B, and the registry was not saved since: twice."""
    await pair.remove(pair.a)
    await pair.checkpoint()
    for _ in range(2):
        await pair.join(pair.b, -10, 25.5)
        pair.assert_on(pair.entry_b)
        pair.drop(pair.b)
        await pair.restart(lose=("device", "entity"))
        assert not pair.devices()
    await pair.join(pair.b, -10, 25.5)
    await pair.restart()
    pair.assert_on(pair.entry_b)
    # A start found it in the registry: the note is not needed any more.
    assert pair.disk[OWNERS]["data"]["removed"] == {}


async def test_a_crash_loses_the_removal(pair: Pair) -> None:
    """Hub A removed it, the registry still has it there; hub B lists it."""
    await pair.remove(pair.a)
    pair.put(pair.b, -10, 25.5)
    await pair.restart(lose=("device", "entity"))
    pair.assert_on(pair.entry_b)
    assert pair.temperature == "25.5"


async def test_the_first_hub_removes_it_afterwards(pair: Pair) -> None:
    await pair.leave(pair.a, -100)
    await pair.join(pair.b, -10, 25.5)
    await pair.remove(pair.a)
    pair.assert_on(pair.entry_b)
    assert pair.temperature == "25.5"
    await pair.hass.config_entries.async_remove(pair.entry_a.entry_id)
    await pair.hass.async_block_till_done()
    pair.assert_on(pair.entry_b)
    assert pair.temperature == "25.5"


@restores_removed
async def test_removed_before_it_joins_the_other_hub(pair: Pair) -> None:
    """A hub that removes a device when it leaves: `device_removed`, then `device_added`."""
    await pair.remove(pair.a)
    assert not pair.devices() and pair.temperature is None
    await pair.restart("a")
    await pair.join(pair.b, -10, 25.5)
    pair.assert_on(pair.entry_b)
    assert pair.temperature == "25.5"


@restores_removed
@pytest.mark.parametrize("first", ["a", "b"])
async def test_left_the_first_hub_while_ha_was_down(pair: Pair, first: str) -> None:
    """Hub A's log says that it left, hub B lists it: no question."""
    pair.drop(pair.a)
    pair.a.api_version = "1.17"
    pair.a.network["registry"] = {"state": "owned"}
    left = {"topic": "device_network", "event": "left", "device": SENSOR_DEV, "rejoin": False}
    pair.a.network_log = [left]
    pair.put(pair.b, -10, 25.5)
    await pair.restart(first)
    await wait_for(pair.hass, lambda: pair.temperature == "25.5")
    pair.assert_on(pair.entry_b)
    assert await pair.issue() is None


async def test_the_first_entry_disabled(pair: Pair) -> None:
    await pair.hass.config_entries.async_set_disabled_by(
        pair.entry_a.entry_id, ConfigEntryDisabler.USER
    )
    await pair.hass.async_block_till_done()
    await pair.join(pair.b, -10, 25.5)
    pair.assert_on(pair.entry_b)
    assert pair.temperature == "25.5"
    pair.put(pair.a, -100, 21.4, **STALE["left"])
    await pair.hass.config_entries.async_set_disabled_by(pair.entry_a.entry_id, None)
    await pair.hass.async_block_till_done()
    pair.assert_on(pair.entry_b)
    # A hub that lists it as left does not take it from a disabled one either.
    await pair.hass.config_entries.async_set_disabled_by(
        pair.entry_b.entry_id, ConfigEntryDisabler.USER
    )
    await pair.reconnect(pair.a)
    (dev,) = pair.devices()
    assert device_entry_ids(dev) == {pair.entry_b.entry_id}


@pytest.mark.parametrize("how", ["hub", "entry"])
async def test_the_second_hub_loses_it(pair: Pair, how: str) -> None:
    """Hub A still lists it: the device is shown there, as it was customised."""
    await pair.leave(pair.a, -100)
    await pair.join(pair.b, -10, 25.5)
    if how == "hub":
        await pair.remove(pair.b)
    else:
        await pair.hass.config_entries.async_remove(pair.entry_b.entry_id)
        await pair.hass.async_block_till_done()
    pair.assert_on(pair.entry_a)
    assert pair.temperature == STATE_UNAVAILABLE


async def test_delete_device_acts_on_its_hub(pair: Pair) -> None:
    await pair.leave(pair.a, -100)
    await pair.join(pair.b, -10, 25.5)
    (dev,) = pair.devices()
    with pytest.raises(ListedElsewhere) as exc:
        await async_remove_config_entry_device(pair.hass, pair.entry_b, dev)
    assert exc.value.translation_placeholders == {
        "name": "Balcony sensor",
        "hub": "Hub B",
        "other": "Hub A",
    }
    assert pair.b.calls("devices/remove") and not pair.a.calls("devices/remove")
    assert SENSOR_DEV not in pair.b.devices
    await pair.hass.async_block_till_done()
    pair.assert_on(pair.entry_a)
    # Once more: from hub A.
    (dev,) = pair.devices()
    assert await async_remove_config_entry_device(pair.hass, pair.entry_a, dev)
    assert SENSOR_DEV not in pair.a.devices


async def test_services_events_and_repairs_address_its_hub(pair: Pair) -> None:
    hass = pair.hass
    # The remote moves from hub B to hub A, which hears a press of it.
    pair.a.devices[REMOTE_DEV] = {
        **pair.b.devices[REMOTE_DEV],
        "last_seen": pair.start,
    }
    await pair.admit(pair.a, device=REMOTE_DEV)
    pair.a.entities[ACTION_UID] = pair.b.entities[ACTION_UID]
    await pair.a.push("devices", {"topic": "device_added", "device": pair.a.devices[REMOTE_DEV]})
    await pair.a.push("entities", {"topic": "entity_added", "entity": pair.a.entities[ACTION_UID]})
    await pair.settle(pair.a)
    (remote,) = pair.devices(REMOTE_DEV)
    assert device_entry_ids(remote) == {pair.entry_a.entry_id}

    await hass.services.async_call(
        DOMAIN, SERVICE_REINTERVIEW, {"device_id": remote.id}, blocking=True
    )
    assert pair.a.calls("devices/reinterview") and not pair.b.calls("devices/reinterview")
    assert {t["type"] for t in await async_get_triggers(hass, remote.id)} == {
        "on",
        "off",
        "brightness_up",
    }
    diagnostics = await async_get_device_diagnostics(hass, pair.entry_a, remote)
    assert diagnostics["device"]["id"] == REMOTE_DEV

    actions = async_capture_events(hass, EVENT_ACTION)
    press = {"topic": "entity_event", "uid": ACTION_UID, "event_type": "on", "attributes": {}}
    for hub in (pair.a, pair.b):  # a device trigger fires once
        await hub.push("entities", press)
        await pair.settle(hub)
    assert [e.data["device_id"] for e in actions] == [remote.id, None]

    # Hub B's stale record is no problem to repair.
    pair.b.devices[REMOTE_DEV] = {
        **pair.b.devices[REMOTE_DEV],
        "available": False,
        "interview": "partial",
    }
    await pair.b.push("devices", {"topic": "device_updated", "device": pair.b.devices[REMOTE_DEV]})
    await pair.settle(pair.b)
    offline = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{pair.entry_b.entry_id}_offline_devices"
    )
    assert hass.states.get(offline).state == "0"
    assert not [
        i for (d, i) in ir.async_get(hass).issues if d == DOMAIN and pair.entry_b.entry_id in i
    ]

    res = await hass.services.async_call(
        DOMAIN,
        "remove_device",
        {"device_id": remote.id, "force": True},
        blocking=True,
        return_response=True,
    )
    assert res["status"] == "removed" and res["listed_by"] == "Hub B"
    assert not pair.b.calls("devices/remove")


async def test_update_and_picture_entities_move(pair: Pair) -> None:
    for hub, entry in ((pair.a, pair.entry_a), (pair.b, pair.entry_b)):
        hub.ota = {SENSOR_DEV: ota_record(SENSOR_DEV, 0x10, 0x11)}
        pair.hass.config_entries.async_update_entry(entry, options={CONF_DEVICE_PICTURES: True})
    await pair.restart("a")
    ents = er.async_get(pair.hass)
    update = ents.async_get_entity_id("update", DOMAIN, f"{SENSOR_DEV}:ota")
    picture = ents.async_get_entity_id("image", DOMAIN, f"{SENSOR_DEV}_picture")
    await pair.leave(pair.a, -100)
    assert pair.hass.states.get(update).state == STATE_UNAVAILABLE
    await pair.join(pair.b, -10, 25.5)
    for entity_id in (update, picture):
        ent = ents.async_get(entity_id)
        assert (ent.config_entry_id, ent.device_id) == (pair.entry_b.entry_id, pair.device_id)
        assert "restored" not in pair.hass.states.get(entity_id).attributes
    await pair.hass.services.async_call("update", "install", {"entity_id": update}, blocking=True)
    assert pair.b.calls("ota/start") and not pair.a.calls("ota/start")

    # Back on hub A, where the option is off by now: no picture is left.
    pair.hass.config_entries.async_update_entry(pair.entry_a, options={})
    await pair.hass.async_block_till_done()
    await pair.remove(pair.b)
    pair.assert_on(pair.entry_a)
    assert ents.async_get(update).config_entry_id == pair.entry_a.entry_id
    assert ents.async_get(picture) is None


async def test_other_devices_stay_where_they_are(
    pair: Pair, caplog: pytest.LogCaptureFixture
) -> None:
    """Each hub's own groups, and other integrations' entries of the device."""
    caplog.set_level(logging.INFO)
    hass = pair.hass
    devs = dr.async_get(hass)
    ieee = ":".join(SENSOR_DEV[3:][i : i + 2] for i in range(0, 16, 2))
    foreign = []
    for domain, ident in (("zha", ieee), ("mqtt", f"zigbee2mqtt_0x{SENSOR_DEV[3:]}")):
        entry = MockConfigEntry(domain=domain)
        entry.add_to_hass(hass)
        dev = devs.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(domain, ident)},
            connections={("zigbee", ieee)} if domain == "zha" else set(),
            name=domain,
        )
        ent = er.async_get(hass).async_get_or_create(
            "sensor", domain, f"{ident}-1", config_entry=entry, device_id=dev.id
        )
        foreign.append((dev, ent))
    await pair.join(pair.b, -10, 25.5)
    pair.assert_on(pair.entry_b)
    for dev, ent in foreign:
        assert devs.async_get(dev.id) == dev
        assert er.async_get(hass).async_get(ent.entity_id) == ent

    group = {**pair.record(0), "id": "grp:0001", "ieee": None, "group": 1}
    for hub in (pair.a, pair.b):
        hub.devices["grp:0001"] = group
        await hub.push("devices", {"topic": "device_added", "device": group})
        await pair.settle(hub)
    for entry in (pair.entry_a, pair.entry_b):
        assert find_device(devs, (DOMAIN, "grp:0001"), entry.entry_id)
    for first in ("a", "b"):
        await pair.restart(first)
        assert device_entry_ids(pair.devices(LIGHT_DEV)[0]) == {pair.entry_a.entry_id}
        assert device_entry_ids(pair.devices(REMOTE_DEV)[0]) == {pair.entry_b.entry_id}
    assert len(moves(caplog)) == 1


async def test_deleted_while_it_moves(pair: Pair) -> None:
    """The device joins hub B, which unloads, while hub A's removal waits for its answer."""
    hass, answered = pair.hass, pair.a._remove

    async def remove(req: dict[str, Any], ok: Any, err: Any) -> None:
        await pair.join(pair.b, -1, 25.5)
        await hass.config_entries.async_unload(pair.entry_b.entry_id)
        await answered(req, ok, err)

    pair.a._remove = remove
    (dev,) = pair.devices()
    with pytest.raises(ListedElsewhere) as exc:
        await async_remove_config_entry_device(hass, pair.entry_a, dev)
    assert exc.value.translation_placeholders["other"] == "Hub B"
    await pair.set_up(pair.entry_b)
    pair.assert_on(pair.entry_b)
    assert pair.temperature == "25.5"


@pytest.mark.parametrize("listed", [True, False], ids=["other_lists_it", "nobody_does"])
async def test_removed_while_it_moves(pair: Pair, listed: bool) -> None:
    """The new hub removes the device before its entries arrived there."""
    if not listed:
        await pair.a.stop()
        await pair.hass.config_entries.async_unload(pair.entry_a.entry_id)
    owners = async_owners(pair.hass)
    save, saving, go = owners._async_save, asyncio.Event(), asyncio.Event()

    async def slow_save() -> None:
        saving.set()
        await go.wait()
        await save()

    with patch.object(owners, "_async_save", slow_save):
        pair.put(pair.b, -10, 25.5)
        added = {"topic": "device_added", "device": pair.b.devices[SENSOR_DEV]}
        joined = {"topic": "device_network", "event": "joined", "decision": "admitted"}
        await pair.b.push("network", {**joined, "device": SENSOR_DEV, "time": 1.0})
        await pair.b.push("devices", added)
        await saving.wait()
        pair.drop(pair.b)
        await pair.b.push("devices", {"topic": "device_removed", "id": SENSOR_DEV})
        await wait_for_seq(pair)
        go.set()
        await pair.hass.async_block_till_done()
    if listed:
        pair.assert_on(pair.entry_a)
        assert pair.temperature == "21.4"
    else:
        assert not pair.devices()
        await pair.a.start(pair.entry_a.data[CONF_PORT])


async def wait_for_seq(pair: Pair) -> None:
    """Hub B's events are handled, while other tasks still wait."""
    async with asyncio.timeout(5):
        while pair.entry_b.runtime_data.seq < pair.b.seq:  # noqa: ASYNC110
            await asyncio.sleep(0.01)


async def test_two_hubs_of_the_same_name(pair: Pair) -> None:
    for entry in (pair.entry_a, pair.entry_b):
        pair.hass.config_entries.async_update_entry(entry, title="My hub")
    await pair.hass.async_block_till_done()
    pair.put(pair.b, -10, 25.5)
    await pair.reconnect(pair.b)
    issue = await pair.issue()
    assert issue is not None
    names = {issue.translation_placeholders[k] for k in ("hub_a", "hub_b")}
    assert names == {f"My hub (127.0.0.1:{h.port})" for h in (pair.a, pair.b)}


@asynccontextmanager
async def slow_saves(pair: Pair) -> AsyncGenerator[Callable[[], Awaitable[None]]]:
    """Every save of a decision waits for `await save()`: things happen meanwhile."""
    owners = async_owners(pair.hass)
    real, waiting, go = owners._async_save, asyncio.Semaphore(0), asyncio.Semaphore(0)

    async def slow() -> None:
        waiting.release()
        await go.acquire()
        await real()

    async def save() -> None:
        async with asyncio.timeout(5):
            await waiting.acquire()
        go.release()
        await asyncio.sleep(0.05)

    with patch.object(owners, "_async_save", slow):
        yield save
        for _ in range(9):  # those that are left
            go.release()
        await pair.hass.async_block_till_done()


async def send(pair: Pair, hub: FakeHub, *events: dict[str, Any]) -> None:
    """Events of a hub, handled while a save waits."""
    for event in events:
        group = "network" if event["topic"].startswith("device_n") else "devices"
        await hub.push(group, event)
    entry = pair.entry_a if hub is pair.a else pair.entry_b
    async with asyncio.timeout(5):
        while entry.runtime_data.seq < hub.seq:  # noqa: ASYNC110
            await asyncio.sleep(0.01)


def joined(name: str = "joined") -> dict[str, Any]:
    event = {"topic": "device_network", "event": name, "decision": "admitted"}
    return {**event, "device": SENSOR_DEV, "time": time.time()}


REMOVED = {"topic": "device_removed", "id": SENSOR_DEV}


async def test_back_and_removed_while_it_moves(pair: Pair) -> None:
    """It joins hub B, rejoins hub A, and hub A removes it, all before the first save ended."""
    async with slow_saves(pair) as save:
        pair.put(pair.b, -10, 25.5)
        added = {"topic": "device_added", "device": pair.b.devices[SENSOR_DEV]}
        await send(pair, pair.b, joined(), added)
        await send(pair, pair.a, joined("rejoined"))
        await save()
        pair.drop(pair.a)
        await send(pair, pair.a, REMOVED)
    pair.assert_on(pair.entry_b)
    await pair.push_all(pair.b, "device_added")
    assert pair.temperature == "25.5"


async def test_removed_by_a_hub_that_unloads_while_it_moves(pair: Pair) -> None:
    async with slow_saves(pair):
        pair.put(pair.b, -10, 25.5)
        added = {"topic": "device_added", "device": pair.b.devices[SENSOR_DEV]}
        await send(pair, pair.b, joined(), added)
        pair.drop(pair.b)
        await send(pair, pair.b, REMOVED)
        await pair.hass.config_entries.async_unload(pair.entry_b.entry_id)
    pair.assert_on(pair.entry_a)
    assert pair.temperature == "21.4"


async def test_admitted_by_a_full_hub_and_imported_later(pair: Pair) -> None:
    await pair.admit(pair.b)
    await pair.b.push("network", {"topic": "device_limit", "device": SENSOR_DEV, "limit": 2})
    pair.put(pair.b, 0, 25.5, interview="imported")
    await pair.push_all(pair.b, "device_added")
    pair.assert_on(pair.entry_a)
    assert await pair.issue() is not None


async def test_removed_while_the_user_is_asked(pair: Pair) -> None:
    """The form is confirmed after the chosen hub removed the device."""
    pair.put(pair.b, -10, 25.5)
    await pair.reconnect(pair.b)
    flow = await pair.fix(hub=pair.entry_b.entry_id)
    await pair.remove(pair.b)
    flow = await repairs_flow_manager(pair.hass).async_configure(flow["flow_id"], {})
    assert (flow["type"], flow.get("reason")) == ("abort", "settled")
    pair.assert_on(pair.entry_a)
    assert pair.temperature == "21.4"


@pytest.mark.parametrize("working", ["a", "b"])
async def test_removed_while_the_user_is_asked_about_two_entries(pair: Pair, working: str) -> None:
    """As before with both device entries set up: neither goes for a hub without the device."""
    dup = await split(pair)
    if dup is None:
        pytest.skip("hubs share one device entry before Home Assistant 2026.8")
    devs, ents = dr.async_get(pair.hass), er.async_get(pair.hass)
    devs.async_update_device(dup.id, name_by_user="Second")
    if working == "b":
        for uid in SENSOR_UIDS:
            ents.async_update_entity(
                pair.entity_id(uid), config_entry_id=pair.entry_b.entry_id, device_id=dup.id
            )
    await pair.set_up(pair.entry_a, pair.entry_b)
    flow = await pair.fix(hub=pair.entry_b.entry_id)
    assert flow["step_id"] == "confirm_merge"
    await pair.remove(pair.b)
    manager = repairs_flow_manager(pair.hass)
    flow = await manager.async_configure(flow["flow_id"], {})
    assert flow["step_id"] == "hubs"
    assert devs.async_get(dup.id) and devs.async_get(pair.device_id)
    # Nor can it be chosen again; hub A is suggested.
    assert default_of(flow, "hub") == pair.entry_a.entry_id
    choice = {"hub": pair.entry_b.entry_id, "devices": [SENSOR_DEV]}
    flow = await manager.async_configure(flow["flow_id"], choice)
    assert flow["errors"] == {"hub": "removed_there"}
    choice["hub"] = pair.entry_a.entry_id
    flow = await manager.async_configure(flow["flow_id"], choice)
    assert flow["step_id"] == "confirm_merge"
    flow = await manager.async_configure(flow["flow_id"], {})
    assert flow["type"] == "create_entry"
    pair.assert_on(pair.entry_a)
    assert pair.temperature == "21.4"
    assert await pair.issue() is None


async def test_the_same_device_chosen_twice(pair: Pair) -> None:
    pair.put(pair.b, -10, 25.5)
    await pair.reconnect(pair.b)
    flow = await pair.fix(hub=pair.entry_b.entry_id, devices=[SENSOR_DEV, SENSOR_DEV])
    async with asyncio.timeout(5):
        flow = await repairs_flow_manager(pair.hass).async_configure(flow["flow_id"], {})
    assert flow["type"] == "create_entry"
    pair.assert_on(pair.entry_b)


async def test_split_again_by_an_older_version(pair: Pair) -> None:
    """A decision never merges device entries that appeared after it."""
    await pair.join(pair.b, -10, 25.5)
    await pair.unload()
    devs = dr.async_get(pair.hass)
    dup = devs.async_get_or_create(
        config_entry_id=pair.entry_a.entry_id, identifiers={(DOMAIN, SENSOR_DEV)}, name="Sensor"
    )
    if dup.id == pair.device_id:
        pytest.skip("hubs share one device entry before Home Assistant 2026.8")
    devs.async_update_device(dup.id, name_by_user="Second")
    await pair.restart()
    assert devs.async_get(dup.id).name_by_user == "Second"
    assert devs.async_get(pair.device_id).name_by_user == "Balcony sensor"
    assert await pair.issue() is not None


async def test_the_old_hub_deleted_while_both_entries_matter(pair: Pair) -> None:
    """The entry of the hub that stays, and the automation that names it, stay."""
    dup = await split(pair)
    if dup is None:
        pytest.skip("hubs share one device entry before Home Assistant 2026.8")
    await refer_to(pair.hass, pair.device_id, dup.id)
    await pair.set_up(pair.entry_a, pair.entry_b)
    await pair.hass.config_entries.async_remove(pair.entry_a.entry_id)
    await pair.hass.async_block_till_done()
    assert dr.async_get(pair.hass).async_get(pair.device_id) is None
    pair.device_id = dup.id
    pair.assert_on(pair.entry_b)
    assert pair.temperature == "25.5"


async def test_requests_for_a_shared_entry_go_to_its_hub(pair: Pair) -> None:
    """Before Home Assistant 2026.8 both hubs were in the one device entry."""
    if await split(pair) is not None:
        pytest.skip("one device entry per hub since Home Assistant 2026.8")
    ents = er.async_get(pair.hass)
    for uid in SENSOR_UIDS:
        ents.async_update_entity(pair.entity_id(uid), config_entry_id=pair.entry_b.entry_id)
    await pair.set_up(pair.entry_a, pair.entry_b)
    await pair.hass.services.async_call(
        DOMAIN,
        "remove_device",
        {"device_id": pair.device_id, "force": True},
        blocking=True,
        return_response=True,
    )
    assert pair.b.calls("devices/remove") and not pair.a.calls("devices/remove")


@pytest.mark.parametrize("how", ["device", "entry"])
async def test_removed_and_two_other_hubs_list_it(pair: Pair, how: str) -> None:
    """Nobody knows which of them has it: it stays as it is, and the user is asked."""
    hass, c = pair.hass, FakeHub()
    c.coordinator_ieee = "00124b0099887766"
    c.devices, c.entities, c.states = {}, {}, {}
    pair.put(c, -10, 23.0)
    pair.put(pair.b, -10, 25.5)
    await pair.reconnect(pair.b)
    await c.start()
    entry_c = make_entry(c, "Hub C")
    entry_c.add_to_hass(hass)
    await pair.set_up(entry_c)
    # Hub A has it, whatever the others say.
    await pair.admit(pair.a, event="rejoined")
    (dev,) = pair.devices()
    if how == "device":
        with pytest.raises(ListedElsewhere) as exc:
            await async_remove_config_entry_device(hass, pair.entry_a, dev)
        assert exc.value.translation_key == "removed_undecided"
        assert exc.value.translation_placeholders["others"] == "Hub B, Hub C"
        pair.assert_on(pair.entry_a)
    else:
        await hass.config_entries.async_remove(pair.entry_a.entry_id)
        await hass.async_block_till_done()
        assert dr.async_get(hass).async_get(dev.id).name_by_user == "Balcony sensor"
    owners = async_owners(hass)
    await wait_for(hass, lambda: getattr(owners, "_timer", None) is None)
    asked = [i for i in ir.async_get(hass).issues.values() if "two_hubs" in i.issue_id]
    assert asked and all(SENSOR_DEV in owners.shared(*i.data.values()) for i in asked)
    # The answer settles all of it.
    await owners.async_choose([SENSOR_DEV], pair.entry_b.entry_id)
    pair.assert_on(pair.entry_b)
    assert pair.temperature == "25.5"
    assert not [i for i in ir.async_get(hass).issues.values() if "two_hubs" in i.issue_id]
    await hass.config_entries.async_unload(entry_c.entry_id)
    await c.stop()


def registries(hass: HomeAssistant) -> str:
    """Both registries' entries of the integration."""
    reg = dr.async_get(hass)
    entries = [e.entry_id for e in hass.config_entries.async_entries(DOMAIN)]
    devices = [d.dict_repr for e in entries for d in dr.async_entries_for_config_entry(reg, e)]
    entities = [
        ent.extended_dict
        for e in entries
        for ent in er.async_entries_for_config_entry(er.async_get(hass), e)
    ]
    rows = [json.dumps(x, default=str, sort_keys=True) for x in (*devices, *entities)]
    return "\n".join(sorted(rows))


async def test_one_hub_stores_and_moves_nothing(
    hass: HomeAssistant,
    fake_hub: FakeHub,
    config_entry: MockConfigEntry,
    storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    hub = config_entry.runtime_data
    before = registries(hass)

    async def push(group: str, event: dict[str, Any]) -> None:
        await fake_hub.push(group, event)
        await wait_for(hass, lambda: hub.seq >= fake_hub.seq)

    # It leaves, rejoins, and the hub reconnects and reloads.
    record = fake_hub.devices[SENSOR_DEV]
    rejoined = {"topic": "device_network", "event": "rejoined", "decision": "admitted"}
    for fields in (LEFT, {}):
        fake_hub.devices[SENSOR_DEV] = {**record, **fields}
        updated = {"topic": "device_updated", "device": fake_hub.devices[SENSOR_DEV]}
        await push("devices", updated)
        await push("network", {**rejoined, "device": SENSOR_DEV, "time": time.time()})
    connections = fake_hub.connections
    await fake_hub.drop()
    await wait_for(hass, lambda: fake_hub.connections > connections and hub.connected)
    del hass.data[DATA_OWNERS]
    await async_owners(hass).async_load()
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert registries(hass) == before
    # A removal is the hub's own business too.
    await config_entry.runtime_data.async_remove_request(SENSOR_DEV, force=True)
    await hass.async_block_till_done()
    assert find_device(dr.async_get(hass), (DOMAIN, SENSOR_DEV), config_entry.entry_id) is None

    assert OWNERS not in storage
    assert all("gp" not in r["topics"] for r in fake_hub.calls("subscribe"))
    assert not [i for i in ir.async_get(hass).issues.values() if "two_hubs" in i.issue_id]
    assert not [r for r in caplog.records if r.name.endswith(".owners")]
    await hass.config_entries.async_unload(config_entry.entry_id)
