"""Zigbee groups (device-support 14.9): group devices, their light and
scene entities, commands; group devices removed in HA delete the group."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from typing import Any

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.zigbee_rs_hub import async_remove_config_entry_device
from custom_components.zigbee_rs_hub.const import DOMAIN
from custom_components.zigbee_rs_hub.hub import find_device
from custom_components.zigbee_rs_hub.owners import device_entry_ids
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component

from .fake_hub import FakeHub, entity, state
from .test_device_move import make_entry
from .test_init import wait_for

GROUP_DEV = "grp:0001"
GROUP_LIGHT = f"{GROUP_DEV}:0:light"
GROUP_SCENE = f"{GROUP_DEV}:0:scene_1"


def group_device() -> dict:
    """A group device record as the hub sends it."""
    return {
        "id": GROUP_DEV,
        "group": 1,
        "ieee": None,
        "nwk": None,
        "src_id": None,
        "manufacturer": "zigbee-rs",
        "model": "Zigbee group",
        "model_id": "0x0001",
        "name": "Kitchen",
        "via": "hub",
        "power": "mains",
        "available": True,
        "last_seen": None,
        "warnings": [],
        "interview": "complete",
        "disabled": False,
        "definition": [],
    }


@pytest.fixture
async def with_group(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry
) -> AsyncGenerator[MockConfigEntry]:
    """The fake network plus a group with a light and a scene."""
    fake_hub.devices[GROUP_DEV] = group_device()
    for e in [
        entity(
            GROUP_LIGHT,
            "light",
            capabilities={
                "supported_color_modes": ["color_temp"],
                "supported_features": ["transition"],
                "min_color_temp_kelvin": 2203,
                "max_color_temp_kelvin": 6536,
            },
        ),
        entity(GROUP_SCENE, "scene", name="Evening"),
    ]:
        fake_hub.entities[e["uid"]] = e
    fake_hub.states[GROUP_LIGHT] = state(
        GROUP_LIGHT, "on", brightness=200, color_temp_kelvin=2700, color_mode="color_temp"
    )
    fake_hub.states[GROUP_SCENE] = state(GROUP_SCENE, None)
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    yield config_entry
    await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()


def eid(hass: HomeAssistant, platform: str, uid: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, uid)
    assert entity_id is not None, uid
    return entity_id


async def test_group_device_light_and_scene(
    hass: HomeAssistant, fake_hub: FakeHub, with_group: MockConfigEntry
) -> None:
    dev = find_device(dr.async_get(hass), (DOMAIN, GROUP_DEV), with_group.entry_id)
    assert dev is not None
    assert (dev.name, dev.manufacturer, dev.model) == ("Kitchen", "zigbee-rs", "Zigbee group")
    assert dev.serial_number is None

    light = eid(hass, "light", GROUP_LIGHT)
    assert light == "light.kitchen"
    st = hass.states.get(light)
    assert st.state == STATE_ON
    assert st.attributes["brightness"] == 200

    scene = eid(hass, "scene", GROUP_SCENE)
    assert scene == "scene.kitchen_evening"
    await hass.services.async_call("scene", "turn_on", {ATTR_ENTITY_ID: scene}, blocking=True)
    await hass.services.async_call(
        "scene", "turn_on", {ATTR_ENTITY_ID: scene, "transition": 2}, blocking=True
    )
    calls = fake_hub.calls("entities/command")
    assert [(c["uid"], c["command"], c["params"]) for c in calls] == [
        (GROUP_SCENE, "activate", {}),
        (GROUP_SCENE, "activate", {"transition": 2}),
    ]

    await hass.services.async_call(
        "light", "turn_on", {ATTR_ENTITY_ID: light, "brightness": 100}, blocking=True
    )
    last = fake_hub.calls("entities/command")[-1]
    assert (last["uid"], last["command"], last["params"]) == (
        GROUP_LIGHT,
        "turn_on",
        {"brightness": 100},
    )


async def test_removing_the_group_device_deletes_the_group(
    hass: HomeAssistant, fake_hub: FakeHub, with_group: MockConfigEntry
) -> None:
    dev = find_device(dr.async_get(hass), (DOMAIN, GROUP_DEV), with_group.entry_id)
    assert await async_remove_config_entry_device(hass, with_group, dev)
    assert fake_hub.calls("devices/remove")[-1]["device"] == GROUP_DEV


# Two hubs, each with its own group 1.


class TwoHubs:
    """Hub A's group 1 is `Kitchen`, hub B's is `Garden`."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.a, self.b = FakeHub(), FakeHub()
        self.b.coordinator_ieee = "00124b00aabbccdd"
        for hub, name in ((self.a, "Kitchen"), (self.b, "Garden")):
            hub.devices, hub.entities, hub.states = {}, {}, {}
            self.put(hub, name)

    @staticmethod
    def put(hub: FakeHub, name: str) -> None:
        hub.devices[GROUP_DEV] = {**group_device(), "name": name}
        hub.entities[GROUP_LIGHT] = entity(
            GROUP_LIGHT, "light", capabilities={"supported_color_modes": ["onoff"]}
        )
        hub.entities[GROUP_SCENE] = entity(GROUP_SCENE, "scene", name="Evening")
        hub.states[GROUP_LIGHT] = state(GROUP_LIGHT, "on", color_mode="onoff")
        hub.states[GROUP_SCENE] = state(GROUP_SCENE, None)

    async def start(self) -> None:
        # Before there are entries: it would set up both.
        assert await async_setup_component(self.hass, DOMAIN, {})
        await self.a.start()
        await self.b.start()
        self.entry_a, self.entry_b = make_entry(self.a, "Hub A"), make_entry(self.b, "Hub B")
        self.entry_a.add_to_hass(self.hass)
        self.entry_b.add_to_hass(self.hass)

    async def load(self, *entries: MockConfigEntry) -> None:
        for entry in entries:
            assert await self.hass.config_entries.async_setup(entry.entry_id)
        await self.hass.async_block_till_done()

    async def unload(self) -> None:
        for entry in (self.entry_a, self.entry_b):
            if entry.state is ConfigEntryState.LOADED:
                await self.hass.config_entries.async_unload(entry.entry_id)
        await self.hass.async_block_till_done()

    def ids(self, entry: MockConfigEntry) -> dict[str, str]:
        """The entry's group entities: entity ID -> unique ID."""
        return {
            e.entity_id: e.unique_id
            for e in er.async_entries_for_config_entry(er.async_get(self.hass), entry.entry_id)
            if GROUP_DEV in e.unique_id
        }

    def light(self, entry: MockConfigEntry) -> str:
        return next(e for e in self.ids(entry) if e.startswith("light."))

    async def assert_controls(self) -> None:
        """Each entry's light switches its own hub's group."""
        for entry, hub, other in (
            (self.entry_a, self.a, self.b),
            (self.entry_b, self.b, self.a),
        ):
            light = self.light(entry)
            assert self.hass.states.get(light).state == STATE_ON
            before = len(hub.calls("entities/command")), len(other.calls("entities/command"))
            await self.hass.services.async_call(
                "light", "turn_off", {ATTR_ENTITY_ID: light}, blocking=True
            )
            after = len(hub.calls("entities/command")), len(other.calls("entities/command"))
            assert after == (before[0] + 1, before[1])
            assert hub.calls("entities/command")[-1]["uid"] == GROUP_LIGHT

    async def drop_group(self, hub: FakeHub) -> None:
        """The hub deletes its group."""
        for uid in (GROUP_LIGHT, GROUP_SCENE):
            hub.entities.pop(uid)
            hub.states.pop(uid)
            await hub.push("entities", {"topic": "entity_removed", "uid": uid})
        hub.devices.pop(GROUP_DEV)
        await hub.push("devices", {"topic": "device_removed", "id": GROUP_DEV})
        entry = self.entry_a if hub is self.a else self.entry_b
        await wait_for(self.hass, lambda: entry.runtime_data.seq >= hub.seq)
        await self.hass.async_block_till_done()


@pytest.fixture
async def two(hass: HomeAssistant) -> AsyncGenerator[TwoHubs]:
    hubs = TwoHubs(hass)
    await hubs.start()
    yield hubs
    await hubs.unload()
    await hubs.a.stop()
    await hubs.b.stop()


def prefixed(entry: MockConfigEntry) -> set[str]:
    return {f"{entry.entry_id}_{uid}" for uid in (GROUP_LIGHT, GROUP_SCENE)}


async def test_same_group_number_on_two_hubs(
    hass: HomeAssistant, two: TwoHubs, caplog: pytest.LogCaptureFixture
) -> None:
    """Both are there, each controls its hub, whichever hub loads first."""
    await two.load(two.entry_a, two.entry_b)
    ids = two.ids(two.entry_a), two.ids(two.entry_b)
    assert set(ids[0].values()) == {GROUP_LIGHT, GROUP_SCENE}
    assert set(ids[1].values()) == prefixed(two.entry_b)
    await two.assert_controls()
    for order in ((two.entry_b, two.entry_a), (two.entry_a, two.entry_b)):
        await two.unload()
        await two.load(*order)
        assert (two.ids(two.entry_a), two.ids(two.entry_b)) == ids
        await two.assert_controls()
    assert "does not generate unique IDs" not in caplog.text


async def test_two_hubs_with_the_same_group_load_together(
    hass: HomeAssistant, two: TwoHubs, caplog: pytest.LogCaptureFixture
) -> None:
    """Neither has a registry entry when the other one asks for its IDs."""
    await asyncio.gather(two.load(two.entry_a), two.load(two.entry_b))
    assert len(two.ids(two.entry_a)) == len(two.ids(two.entry_b)) == 2
    await two.assert_controls()
    assert "does not generate unique IDs" not in caplog.text


@pytest.mark.parametrize("first", ["a", "b"])
async def test_the_entity_0_14_0_had_stays_with_its_entry(
    hass: HomeAssistant, two: TwoHubs, first: str
) -> None:
    """0.14.0: one entity for both groups, last under hub B; the user named it."""
    dev = dr.async_get(hass).async_get_or_create(
        config_entry_id=two.entry_b.entry_id, identifiers={(DOMAIN, GROUP_DEV)}, name="Garden"
    )
    reg = er.async_get(hass)
    old = reg.async_get_or_create(
        "light",
        DOMAIN,
        GROUP_LIGHT,
        suggested_object_id="terrace",
        config_entry=two.entry_b,
        device_id=dev.id,
    )
    reg.async_update_entity(old.entity_id, name="Terrace")
    entries = (two.entry_a, two.entry_b)
    await two.load(*(entries if first == "a" else reversed(entries)))
    kept = reg.async_get("light.terrace")
    assert (kept.id, kept.unique_id, kept.config_entry_id, kept.name) == (
        old.id,
        GROUP_LIGHT,
        two.entry_b.entry_id,
        "Terrace",
    )
    assert two.ids(two.entry_a)[two.light(two.entry_a)] == f"{two.entry_a.entry_id}_{GROUP_LIGHT}"
    await two.assert_controls()


@pytest.mark.parametrize("gone", ["a", "b"])
async def test_a_group_deleted_on_one_hub(hass: HomeAssistant, two: TwoHubs, gone: str) -> None:
    """The other hub's group stays as it is, also after the number is used again."""
    await two.load(two.entry_a, two.entry_b)
    hub, entry, left = (
        (two.a, two.entry_a, two.entry_b) if gone == "a" else (two.b, two.entry_b, two.entry_a)
    )
    ids = two.ids(left)
    await two.drop_group(hub)
    assert two.ids(entry) == {}
    assert find_device(dr.async_get(hass), (DOMAIN, GROUP_DEV), entry.entry_id) is None
    assert two.ids(left) == ids
    assert hass.states.get(two.light(left)).state == STATE_ON

    two.put(hub, "Porch")
    await hub.push("devices", {"topic": "device_added", "device": hub.devices[GROUP_DEV]})
    for ent in hub.entities.values():
        await hub.push("entities", {"topic": "entity_added", "entity": ent})
    await hub.push("entities", {"topic": "entity_state", **hub.states[GROUP_LIGHT]})
    await wait_for(hass, lambda: len(two.ids(entry)) == 2)
    await wait_for(hass, lambda: hass.states.get(two.light(entry)).state == STATE_ON)
    assert two.ids(left) == ids
    await two.assert_controls()


async def test_scene_deleted_while_disconnected(hass: HomeAssistant, two: TwoHubs) -> None:
    """The clean-up after a reconnect knows the longer IDs too."""
    await two.load(two.entry_a, two.entry_b)
    ids = two.ids(two.entry_a)
    await hass.config_entries.async_unload(two.entry_b.entry_id)
    two.b.entities.pop(GROUP_SCENE)
    two.b.states.pop(GROUP_SCENE)
    await two.load(two.entry_b)
    assert set(two.ids(two.entry_b).values()) == {f"{two.entry_b.entry_id}_{GROUP_LIGHT}"}
    assert two.ids(two.entry_a) == ids


async def test_the_other_hub_is_deleted(hass: HomeAssistant, two: TwoHubs) -> None:
    await two.load(two.entry_a, two.entry_b)
    ids = two.ids(two.entry_b)
    await hass.config_entries.async_remove(two.entry_a.entry_id)
    await hass.async_block_till_done()
    await hass.config_entries.async_reload(two.entry_b.entry_id)
    await hass.async_block_till_done()
    assert two.ids(two.entry_b) == ids
    assert hass.states.get(two.light(two.entry_b)).state == STATE_ON


async def test_remove_device_action_with_the_same_group_on_two_hubs(
    hass: HomeAssistant, two: TwoHubs
) -> None:
    """Never the group of the hub that happens to be the first."""
    await two.load(two.entry_a, two.entry_b)
    dev = find_device(dr.async_get(hass), (DOMAIN, GROUP_DEV), two.entry_b.entry_id)
    call: dict[str, Any] = {
        "domain": DOMAIN,
        "service": "remove_device",
        "service_data": {"device_id": dev.id},
        "blocking": True,
    }
    if len(device_entry_ids(dev)) > 1:  # Home Assistant before 2026.8
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(**call)
        assert not two.b.calls("devices/remove")
    else:
        await hass.services.async_call(**call)
        assert two.b.calls("devices/remove")[-1]["device"] == GROUP_DEV
    assert not two.a.calls("devices/remove")
