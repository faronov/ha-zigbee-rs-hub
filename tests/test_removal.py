"""Device removal: hubs since API 1.6 keep a device until it confirms its
leave (a sleeping one until it wakes up); the repair issues and their fix
flows (force, keep), the `remove_device` service, older hubs."""

from __future__ import annotations

from typing import Any

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.zigbee_rs_hub import async_remove_config_entry_device
from custom_components.zigbee_rs_hub.const import DOMAIN
from custom_components.zigbee_rs_hub.hub import RemovalIncomplete, find_device
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from .fake_hub import ACTION_UID, LIGHT_DEV, NOW, REMOTE_DEV, SENSOR_DEV, FakeHub
from .test_init import wait_for


async def setup(hass: HomeAssistant, hub: FakeHub, entry: MockConfigEntry, api: str) -> None:
    hub.api_version = api
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert await async_setup_component(hass, "repairs", {})


def device(hass: HomeAssistant, entry: MockConfigEntry, dev: str) -> dr.DeviceEntry | None:
    return find_device(dr.async_get(hass), (DOMAIN, dev), entry.entry_id)


def issue(hass: HomeAssistant, kind: str, entry: MockConfigEntry, dev: str) -> ir.IssueEntry | None:
    ident = f"{kind}_{entry.entry_id}_{dev.replace(':', '_')}"
    return ir.async_get(hass).async_get_issue(DOMAIN, ident)


def local(ts: float) -> str:
    return dt_util.as_local(dt_util.utc_from_timestamp(ts)).strftime("%Y-%m-%d %H:%M")


async def delete(hass: HomeAssistant, entry: MockConfigEntry, dev: str) -> bool:
    """HA's "Delete device", as its websocket command does it."""
    ha_dev = device(hass, entry, dev)
    assert ha_dev is not None
    removed = await async_remove_config_entry_device(hass, entry, ha_dev)
    if removed and dr.async_get(hass).async_get(ha_dev.id):
        dr.async_get(hass).async_remove_device(ha_dev.id)
    return removed


async def fix(hass: HomeAssistant, ident: str, choice: str) -> dict[str, Any]:
    """The issue's fix flow: the menu, then `choice` confirmed."""
    manager = repairs_flow_manager(hass)
    assert manager is not None
    flow = await manager.async_init(DOMAIN, data={"issue_id": ident})
    assert flow["type"] == "menu"
    assert flow["menu_options"] == ["force", "keep"]
    flow = await manager.async_configure(flow["flow_id"], {"next_step_id": choice})
    assert flow["type"] == "form" and flow["step_id"] == choice
    return await manager.async_configure(flow["flow_id"], {})


async def test_removed_once_the_device_confirms(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry
) -> None:
    await setup(hass, fake_hub, config_entry, "1.6")
    assert await delete(hass, config_entry, LIGHT_DEV)
    req = fake_hub.calls("devices/remove")[-1]
    assert req["device"] == LIGHT_DEV and "force" not in req and "cancel" not in req
    assert device(hass, config_entry, LIGHT_DEV) is None
    assert LIGHT_DEV not in config_entry.runtime_data.devices
    assert issue(hass, "removal_pending", config_entry, LIGHT_DEV) is None
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_sleeping_device_removed_when_it_wakes_up(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, hass_ws_client
) -> None:
    fake_hub.removal[REMOTE_DEV] = "sleeping"
    await setup(hass, fake_hub, config_entry, "1.6")
    assert await async_setup_component(hass, "config", {})
    remote = device(hass, config_entry, REMOTE_DEV)
    client = await hass_ws_client(hass)
    await client.send_json_auto_id(
        {
            "type": "config/device_registry/remove_config_entry",
            "config_entry_id": config_entry.entry_id,
            "device_id": remote.id,
        }
    )
    response = await client.receive_json()
    # Refused with the reason; the device stays for now.
    assert not response["success"]
    message = response["error"]["message"]
    assert message.startswith("Removal pending: Remote will be removed when it wakes up")
    assert local(NOW + 3600) in message
    assert device(hass, config_entry, REMOTE_DEV) is not None
    pending = issue(hass, "removal_pending", config_entry, REMOTE_DEV)
    assert pending is not None and pending.is_fixable
    assert pending.translation_placeholders == {
        "hub": "zigbee-rs hub",
        "name": "Remote",
        "deadline": local(NOW + 3600),
    }

    # It woke up and confirmed: gone from HA, the issue too.
    await fake_hub.end_removal(REMOTE_DEV, "removed")
    await wait_for(hass, lambda: device(hass, config_entry, REMOTE_DEV) is None)
    assert issue(hass, "removal_pending", config_entry, REMOTE_DEV) is None
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_confirmed_while_the_answer_was_on_its_way(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry
) -> None:
    """The `removing` answer, `device_removal` and `device_removed` read at
    once: the events are handled before the request resumes."""
    fake_hub.removal[REMOTE_DEV] = "race"
    await setup(hass, fake_hub, config_entry, "1.6")
    assert await delete(hass, config_entry, REMOTE_DEV)
    assert device(hass, config_entry, REMOTE_DEV) is None
    assert REMOTE_DEV not in config_entry.runtime_data.devices
    assert issue(hass, "removal_pending", config_entry, REMOTE_DEV) is None
    assert issue(hass, "removal_failed", config_entry, REMOTE_DEV) is None
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_removed_while_disconnected(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry
) -> None:
    fake_hub.removal[REMOTE_DEV] = "sleeping"
    await setup(hass, fake_hub, config_entry, "1.6")
    with pytest.raises(RemovalIncomplete):
        await delete(hass, config_entry, REMOTE_DEV)
    assert issue(hass, "removal_pending", config_entry, REMOTE_DEV) is not None
    rec = dict(fake_hub.devices[REMOTE_DEV])
    action = fake_hub.entities[ACTION_UID]

    # It woke up and left while the hub was away: the reconnect's snapshot
    # no longer lists it.
    fake_hub.devices.pop(REMOTE_DEV)
    fake_hub.entities.pop(ACTION_UID)
    fake_hub.states.pop(ACTION_UID)
    connections = fake_hub.connections
    await fake_hub.drop()
    await wait_for(hass, lambda: fake_hub.connections > connections)
    await wait_for(hass, lambda: device(hass, config_entry, REMOTE_DEV) is None)
    assert issue(hass, "removal_pending", config_entry, REMOTE_DEV) is None
    assert er.async_get(hass).async_get_entity_id("event", DOMAIN, ACTION_UID) is None
    assert device(hass, config_entry, LIGHT_DEV) is not None

    # Paired again: the device and its entities come back.
    rec = {k: v for k, v in rec.items() if not k.startswith("removal")}
    fake_hub.devices[REMOTE_DEV] = rec
    fake_hub.entities[ACTION_UID] = action
    await fake_hub.push("devices", {"topic": "device_added", "device": rec})
    await fake_hub.push("entities", {"topic": "entity_added", "entity": action})
    await wait_for(
        hass,
        lambda: er.async_get(hass).async_get_entity_id("event", DOMAIN, ACTION_UID) is not None,
    )
    assert device(hass, config_entry, REMOTE_DEV) is not None
    await hass.config_entries.async_unload(config_entry.entry_id)


OWNED = {"registry": {"state": "owned"}}


def logged(event: str, **fields: Any) -> dict[str, Any]:
    """A `network/events` entry of the remote."""
    return {"topic": "device_network", "event": event, "device": REMOTE_DEV, "nwk": 1, **fields}


@pytest.mark.parametrize("how", ["reconnect", "restart"])
async def test_left_while_disconnected(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, how: str
) -> None:
    """The hub (API 1.17) removed a device that left by itself; nobody told HA."""
    await setup(hass, fake_hub, config_entry, "1.17")
    remote = device(hass, config_entry, REMOTE_DEV)
    dr.async_get(hass).async_update_device(remote.id, name_by_user="Bedside")
    record, action = fake_hub.devices.pop(REMOTE_DEV), fake_hub.entities.pop(ACTION_UID)
    fake_hub.network.update(OWNED)
    fake_hub.network_log = [logged("joined", decision="admitted"), logged("left", rejoin=False)]
    if how == "reconnect":
        await fake_hub.drop()
    else:
        await hass.config_entries.async_reload(config_entry.entry_id)
    await wait_for(hass, lambda: device(hass, config_entry, REMOTE_DEV) is None)
    assert er.async_get(hass).async_get_entity_id("event", DOMAIN, ACTION_UID) is None
    assert device(hass, config_entry, LIGHT_DEV) is not None

    # It joins again.
    await wait_for(hass, lambda: config_entry.runtime_data.connected)
    fake_hub.devices[REMOTE_DEV], fake_hub.entities[ACTION_UID] = record, action
    await fake_hub.push("devices", {"topic": "device_added", "device": record})
    await fake_hub.push("entities", {"topic": "entity_added", "entity": action})
    await wait_for(hass, lambda: device(hass, config_entry, REMOTE_DEV) is not None)
    if hasattr(dr.DeletedDeviceEntry, "name_by_user"):  # Home Assistant 2025.7
        assert device(hass, config_entry, REMOTE_DEV).name_by_user == "Bedside"
    await hass.config_entries.async_unload(config_entry.entry_id)


LEFT_LOG = [logged("left", rejoin=False)]


@pytest.mark.parametrize(
    ("network", "log", "api", "empty"),
    [
        (OWNED, [], "1.17", False),  # after a restore, or the hub restarted since
        (OWNED, [*LEFT_LOG, logged("rejoined", decision="admitted")], "1.17", False),
        (OWNED, [logged("left", rejoin=True)], "1.17", False),
        (OWNED, [logged("aged_out")], "1.17", False),
        ({"registry": {"state": "foreign"}}, LEFT_LOG, "1.17", False),
        ({"registry": {"state": "unverified"}}, LEFT_LOG, "1.17", False),
        ({}, LEFT_LOG, "1.17", False),
        (OWNED, LEFT_LOG, "1.17", True),
        (OWNED, LEFT_LOG, "1.3", False),
    ],
    ids=[
        "not_logged",
        "back",
        "rejoins",
        "aged_out",
        "foreign",
        "unverified",
        "unknown_registry",
        "empty_list",
        "old_hub",
    ],
)
async def test_missing_from_the_list_is_no_removal(
    hass: HomeAssistant,
    fake_hub: FakeHub,
    config_entry: MockConfigEntry,
    network: dict[str, Any],
    log: list[dict[str, Any]],
    api: str,
    empty: bool,
) -> None:
    await setup(hass, fake_hub, config_entry, api)
    if empty:
        fake_hub.devices, fake_hub.entities, fake_hub.states = {}, {}, {}
    else:
        fake_hub.devices.pop(REMOTE_DEV)
        fake_hub.entities.pop(ACTION_UID)
    fake_hub.network.update(network)
    fake_hub.network_log = log
    # `hub/system` is read after the check.
    checks = len(fake_hub.calls("hub/system"))
    await hass.config_entries.async_reload(config_entry.entry_id)
    await wait_for(hass, lambda: len(fake_hub.calls("hub/system")) > checks)
    await hass.async_block_till_done()
    assert config_entry.runtime_data.connected
    assert device(hass, config_entry, REMOTE_DEV) is not None
    assert er.async_get(hass).async_get_entity_id("event", DOMAIN, ACTION_UID) is not None
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_sleeping_device_did_not_wake_up(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry
) -> None:
    fake_hub.removal[REMOTE_DEV] = "sleeping"
    await setup(hass, fake_hub, config_entry, "1.6")
    with pytest.raises(RemovalIncomplete) as exc:
        await delete(hass, config_entry, REMOTE_DEV)
    assert exc.value.translation_key == "removal_pending"
    assert issue(hass, "removal_pending", config_entry, REMOTE_DEV) is not None

    # The removal failed after its deadline: the failure replaces the notice.
    message = "the device did not answer: it did not wake up, or ignored the leave request"
    await fake_hub.end_removal(REMOTE_DEV, "remove_failed", message)
    await wait_for(hass, lambda: issue(hass, "removal_failed", config_entry, REMOTE_DEV))
    assert issue(hass, "removal_pending", config_entry, REMOTE_DEV) is None
    failed = issue(hass, "removal_failed", config_entry, REMOTE_DEV)
    assert failed.severity is ir.IssueSeverity.ERROR and failed.is_fixable
    assert failed.translation_placeholders["message"] == message

    # Keep: the removal is cancelled, the device stays.
    result = await fix(hass, failed.issue_id, "keep")
    assert result["type"] == "create_entry"
    assert fake_hub.calls("devices/remove")[-1]["cancel"] is True
    await wait_for(hass, lambda: "removal" not in config_entry.runtime_data.devices[REMOTE_DEV])
    assert issue(hass, "removal_failed", config_entry, REMOTE_DEV) is None
    assert device(hass, config_entry, REMOTE_DEV) is not None
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_remove_failed_then_forced_from_repairs(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry
) -> None:
    # An offline mains device: no answer within 15 s.
    fake_hub.removal[LIGHT_DEV] = "fail"
    await setup(hass, fake_hub, config_entry, "1.6")
    with pytest.raises(RemovalIncomplete) as exc:
        await delete(hass, config_entry, LIGHT_DEV)
    assert exc.value.translation_key == "removal_failed"
    assert exc.value.translation_placeholders == {
        "name": "Dimmer",
        "message": "no answer from the device",
    }
    assert device(hass, config_entry, LIGHT_DEV) is not None
    failed = issue(hass, "removal_failed", config_entry, LIGHT_DEV)
    assert failed is not None and failed.is_fixable
    assert failed.translation_placeholders["message"] == "no answer from the device"
    # The record's update (`removal: remove_failed`) keeps it.
    await wait_for(
        hass,
        lambda: config_entry.runtime_data.devices[LIGHT_DEV].get("removal") == "remove_failed",
    )
    assert issue(hass, "removal_failed", config_entry, LIGHT_DEV) is not None

    result = await fix(hass, failed.issue_id, "force")
    assert result["type"] == "create_entry"
    assert fake_hub.calls("devices/remove")[-1]["force"] is True
    assert device(hass, config_entry, LIGHT_DEV) is None
    assert issue(hass, "removal_failed", config_entry, LIGHT_DEV) is None
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_removal_started_on_the_hub(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry
) -> None:
    """Removals from the hub's web UI or MQTT: shown from the device records."""
    await setup(hass, fake_hub, config_entry, "1.6")

    async def update(dev: str, **fields: Any) -> None:
        await fake_hub._set_removal(dev, **fields)
        await wait_for(
            hass,
            lambda: config_entry.runtime_data.devices[dev].get("removal") == fields.get("removal"),
        )

    # A mains device has 15 s: not worth an issue while it waits.
    await update(LIGHT_DEV, removal="removing", removal_since=NOW, removal_deadline=NOW + 15)
    assert issue(hass, "removal_pending", config_entry, LIGHT_DEV) is None
    await update(
        LIGHT_DEV,
        removal="remove_failed",
        removal_since=NOW + 15,
        removal_reason="refused",
        removal_message="the device refused to leave (status 0x84 NOT_SUPPORTED)",
    )
    failed = issue(hass, "removal_failed", config_entry, LIGHT_DEV)
    assert failed.translation_placeholders["message"].startswith("the device refused")

    # A sleeping device's: shown, also after a reconnect.
    await update(REMOTE_DEV, removal="removing", removal_since=NOW, removal_deadline=NOW + 7200)
    assert issue(hass, "removal_pending", config_entry, REMOTE_DEV) is not None
    connections = fake_hub.connections
    await fake_hub.drop()
    await wait_for(hass, lambda: fake_hub.connections > connections)
    await wait_for(hass, lambda: config_entry.runtime_data.connected)
    assert issue(hass, "removal_pending", config_entry, REMOTE_DEV) is not None
    assert issue(hass, "removal_failed", config_entry, LIGHT_DEV) is not None

    # Cancelled on the hub; the other one removed.
    await fake_hub.end_removal(REMOTE_DEV, "cancelled")
    await wait_for(hass, lambda: issue(hass, "removal_pending", config_entry, REMOTE_DEV) is None)
    await fake_hub.end_removal(LIGHT_DEV, "removed")
    await wait_for(hass, lambda: device(hass, config_entry, LIGHT_DEV) is None)
    assert issue(hass, "removal_failed", config_entry, LIGHT_DEV) is None
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_remove_device_service(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry
) -> None:
    fake_hub.removal[REMOTE_DEV] = "sleeping"
    await setup(hass, fake_hub, config_entry, "1.6")

    async def call(dev: str, **data: Any) -> dict[str, Any]:
        ha_dev = device(hass, config_entry, dev)
        return await hass.services.async_call(
            DOMAIN,
            "remove_device",
            {"device_id": ha_dev.id, **data},
            blocking=True,
            return_response=True,
        )

    res = await call(REMOTE_DEV)
    assert res == {
        "device": REMOTE_DEV,
        "status": "removing",
        "deadline": dt_util.utc_from_timestamp(NOW + 3600).isoformat(),
    }
    assert issue(hass, "removal_pending", config_entry, REMOTE_DEV) is not None
    res = await call(REMOTE_DEV, cancel=True)
    assert res["status"] == "cancelled"
    assert issue(hass, "removal_pending", config_entry, REMOTE_DEV) is None
    assert device(hass, config_entry, REMOTE_DEV) is not None

    res = await call(SENSOR_DEV, force=True)
    assert res["status"] == "removed"
    assert fake_hub.calls("devices/remove")[-1]["force"] is True
    assert device(hass, config_entry, SENSOR_DEV) is None
    with pytest.raises(Exception, match="exclude each other"):
        await call(LIGHT_DEV, force=True, cancel=True)
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_older_hub_removes_at_once(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry
) -> None:
    """Hubs before API 1.6 (0.4.3 and older) remove the device at once."""
    fake_hub.removal[LIGHT_DEV] = "fail"
    await setup(hass, fake_hub, config_entry, "1.5")
    assert await delete(hass, config_entry, LIGHT_DEV)
    assert fake_hub.calls("devices/remove")[-1] == {
        "id": fake_hub.calls("devices/remove")[-1]["id"],
        "type": "devices/remove",
        "device": LIGHT_DEV,
    }
    assert device(hass, config_entry, LIGHT_DEV) is None
    assert issue(hass, "removal_failed", config_entry, LIGHT_DEV) is None

    remote = device(hass, config_entry, REMOTE_DEV)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "remove_device", {"device_id": remote.id, "cancel": True}, blocking=True
        )
    res = await hass.services.async_call(
        DOMAIN,
        "remove_device",
        {"device_id": remote.id, "force": True},
        blocking=True,
        return_response=True,
    )
    assert res == {"device": REMOTE_DEV, "status": "removed", "deadline": None}
    assert fake_hub.calls("devices/remove")[-1]["force"] is True
    await wait_for(hass, lambda: device(hass, config_entry, REMOTE_DEV) is None)
    await hass.config_entries.async_unload(config_entry.entry_id)
