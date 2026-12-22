"""The hub's alarm panel (IAS ACE, hub API 1.16) as an alarm control panel."""

from __future__ import annotations

import asyncio
import json
import logging

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
)

from custom_components.zigbee_rs_hub import alarm
from custom_components.zigbee_rs_hub.const import DOMAIN
from custom_components.zigbee_rs_hub.diagnostics import async_get_config_entry_diagnostics
from homeassistant.components.alarm_control_panel import AlarmControlPanelState
from homeassistant.const import ATTR_CODE, ATTR_ENTITY_ID, EVENT_CALL_SERVICE, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from .fake_hub import FakeHub
from .test_init import wait_for

CODE = "Tr0ub4dor&3"
WRONG = "Wr0ng-c0de"


def panel_id(hass: HomeAssistant, entry: MockConfigEntry) -> str | None:
    return er.async_get(hass).async_get_entity_id(
        "alarm_control_panel", DOMAIN, f"{entry.entry_id}_alarm_panel"
    )


def alarm_requests(fake_hub: FakeHub) -> list[dict]:
    return [
        {k: v for k, v in r.items() if k != "id"}
        for r in fake_hub.requests
        if str(r.get("type", "")).startswith("alarm/")
    ]


async def call(hass: HomeAssistant, service: str, entity_id: str, code: str | None = None) -> None:
    data = {ATTR_ENTITY_ID: entity_id} | ({ATTR_CODE: code} if code is not None else {})
    await hass.services.async_call("alarm_control_panel", service, data, blocking=True)
    await hass.async_block_till_done()


@pytest.fixture
def panel_hub(fake_hub: FakeHub) -> FakeHub:
    """A hub of API 1.16 with its panel enabled."""
    fake_hub.api_version = "1.16"
    fake_hub.alarm.enable(CODE)
    return fake_hub


@pytest.fixture(autouse=True)
def debug_log(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    """Everything the integration logs, to check the code is never in it."""
    caplog.set_level(logging.DEBUG, logger="custom_components.zigbee_rs_hub")
    return caplog


async def _options_menu(hass: HomeAssistant, entry: MockConfigEntry) -> dict:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    return result


@pytest.mark.parametrize("api", ["1.11", "1.15"])
async def test_older_hub_has_no_panel(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, api: str
) -> None:
    """Hubs before API 1.16 are not asked: no entity, no option."""
    fake_hub.api_version = api
    fake_hub.alarm.enable(CODE)
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert alarm_requests(fake_hub) == []
    assert panel_id(hass, config_entry) is None
    assert not hass.states.async_entity_ids("alarm_control_panel")
    assert "alarm_panel" not in (await _options_menu(hass, config_entry))["menu_options"]
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_hub_without_the_panel_answers_unsupported(
    hass: HomeAssistant,
    fake_hub: FakeHub,
    config_entry: MockConfigEntry,
    debug_log: pytest.LogCaptureFixture,
) -> None:
    """A build without the panel (zrh-gw03): `unsupported`, no entity, nothing logged as a problem."""
    fake_hub.api_version = "1.16"
    fake_hub.alarm_build = False
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert [r["type"] for r in alarm_requests(fake_hub)] == ["alarm/get"]
    assert panel_id(hass, config_entry) is None
    assert not hass.states.async_entity_ids("alarm_control_panel")
    assert "alarm_panel" not in (await _options_menu(hass, config_entry))["menu_options"]
    problems = [
        r.getMessage()
        for r in debug_log.records
        if r.levelno >= logging.WARNING and r.name.startswith("custom_components.zigbee_rs_hub")
    ]
    assert problems == []
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_panel_arms_and_disarms_with_its_code(
    hass: HomeAssistant,
    panel_hub: FakeHub,
    setup_entry: MockConfigEntry,
    debug_log: pytest.LogCaptureFixture,
) -> None:
    calls = async_capture_events(hass, EVENT_CALL_SERVICE)
    entity_id = panel_id(hass, setup_entry)
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state.state == AlarmControlPanelState.DISARMED
    assert state.attributes["code_format"] == "text"
    assert state.attributes["code_arm_required"] is False
    assert state.attributes["alarm"] == "none"

    # Arming needs no code here; the exit delay is the hub's.
    panel_hub.alarm.panel["exit_delay_s"] = 30
    await call(hass, "alarm_arm_away", entity_id)
    state = hass.states.get(entity_id)
    assert state.state == AlarmControlPanelState.ARMING
    assert state.attributes["exit_delay"] == 30
    assert state.attributes["delay_ends"] is not None
    # The delay ends on the hub: its event.
    await panel_hub.push_alarm(state="armed_away", seconds_remaining=0)
    await wait_for(hass, lambda: hass.states.get(entity_id).state == "armed_away")
    assert hass.states.get(entity_id).attributes["delay_ends"] is None

    # Disarming needs the code, as from a keypad; a wrong one changes nothing.
    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "alarm_disarm", entity_id)
    assert err.value.translation_key == "alarm_code_required"
    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "alarm_disarm", entity_id, WRONG)
    assert err.value.translation_key == "alarm_invalid_code"
    assert hass.states.get(entity_id).state == AlarmControlPanelState.ARMED_AWAY
    await call(hass, "alarm_disarm", entity_id, CODE)
    assert hass.states.get(entity_id).state == AlarmControlPanelState.DISARMED

    assert alarm_requests(panel_hub) == [
        {"type": "alarm/get"},
        {"type": "alarm/set", "state": "armed_away"},
        {"type": "alarm/set", "state": "disarmed", "code": WRONG},
        {"type": "alarm/set", "state": "disarmed", "code": CODE},
    ]
    # The code is never in the entity's state, the diagnostics or the log.
    diagnostics = await async_get_config_entry_diagnostics(hass, setup_entry)
    assert diagnostics["alarm_panel"]["code_set"] is True
    ours = "\n".join(
        r.getMessage()
        for r in debug_log.get_records("setup") + debug_log.get_records("call")
        if r.name.startswith("custom_components.zigbee_rs_hub")
    )
    assert ours
    for text in (repr(hass.states.async_all()), repr(diagnostics), ours):
        assert CODE not in text
        assert WRONG not in text
    # (HA's own service call carries it, as for every alarm panel, and so does
    # the core's debug log of the call.)
    assert any(c.data["service_data"].get(ATTR_CODE) == CODE for c in calls)


async def test_arming_needs_the_code_when_the_panel_says_so(
    hass: HomeAssistant, panel_hub: FakeHub, setup_entry: MockConfigEntry
) -> None:
    panel_hub.alarm.panel["arm_requires_code"] = True
    await panel_hub.push_alarm()
    entity_id = panel_id(hass, setup_entry)
    await wait_for(hass, lambda: hass.states.get(entity_id).attributes["code_arm_required"] is True)
    with pytest.raises(ServiceValidationError):
        await call(hass, "alarm_arm_night", entity_id)
    with pytest.raises(ServiceValidationError):
        await call(hass, "alarm_arm_home", entity_id, "9")
    assert hass.states.get(entity_id).state == AlarmControlPanelState.DISARMED
    await call(hass, "alarm_arm_home", entity_id, CODE)
    assert hass.states.get(entity_id).state == AlarmControlPanelState.ARMED_HOME
    assert alarm_requests(panel_hub)[1:] == [
        {"type": "alarm/set", "state": "armed_home", "code": "9"},
        {"type": "alarm/set", "state": "armed_home", "code": CODE},
    ]


async def test_trigger_goes_through_the_entry_delay(
    hass: HomeAssistant, panel_hub: FakeHub, setup_entry: MockConfigEntry
) -> None:
    entity_id = panel_id(hass, setup_entry)
    panel_hub.alarm.panel["entry_delay_s"] = 20
    await call(hass, "alarm_trigger", entity_id)
    assert hass.states.get(entity_id).state == AlarmControlPanelState.PENDING
    await panel_hub.push_alarm(state="triggered", alarm="burglar", seconds_remaining=0)
    await wait_for(hass, lambda: hass.states.get(entity_id).state == "triggered")
    assert hass.states.get(entity_id).attributes["alarm"] == "burglar"
    # A keypad's panic: the hub's event.
    await panel_hub.push_alarm(state="triggered", alarm="police_panic")
    await wait_for(hass, lambda: hass.states.get(entity_id).attributes["alarm"] == "police_panic")
    assert alarm_requests(panel_hub)[1:] == [{"type": "alarm/set", "state": "pending"}]


async def test_entity_follows_the_panel_on_and_off(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry
) -> None:
    """Off: no entity; enabled (from the hub's event): it appears; disabled: it goes."""
    fake_hub.api_version = "1.16"
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert panel_id(hass, config_entry) is None

    fake_hub.alarm.code = CODE
    await fake_hub.push_alarm(enabled=True)
    await wait_for(hass, lambda: panel_id(hass, config_entry) is not None)
    entity_id = panel_id(hass, config_entry)
    await wait_for(hass, lambda: hass.states.get(entity_id).state == "disarmed")

    # A reconnect reads the panel again and keeps the entity.
    await fake_hub.drop()
    await wait_for(hass, lambda: len(fake_hub.calls("alarm/get")) == 2)
    await wait_for(hass, lambda: hass.states.get(entity_id).state == "disarmed")

    await fake_hub.push_alarm(enabled=False)
    await wait_for(hass, lambda: panel_id(hass, config_entry) is None)
    assert hass.states.get(entity_id) is None
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_panel_settings_in_the_options(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry
) -> None:
    """Enabled with its code from the options; the code is sent, never stored or shown."""
    fake_hub.api_version = "1.16"
    calls = async_capture_events(hass, EVENT_CALL_SERVICE)
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    result = await _options_menu(hass, config_entry)
    assert "alarm_panel" in result["menu_options"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "alarm_panel"}
    )
    assert result["step_id"] == "alarm_panel"
    form = {
        "enabled": True,
        "clear_code": False,
        "arm_requires_code": False,
        "exit_delay_s": 0,
        "entry_delay_s": 0,
    }
    # The hub refuses enabling without a code.
    result = await hass.config_entries.options.async_configure(result["flow_id"], form)
    assert result["errors"] == {"base": "alarm_rejected"}
    assert "needs a code" in result["description_placeholders"]["error"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {**form, "code": CODE, "arm_requires_code": True, "exit_delay_s": 45.0},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert alarm_requests(fake_hub)[1:] == [
        {"type": "alarm/config", "enabled": True},
        {
            "type": "alarm/config",
            "enabled": True,
            "arm_requires_code": True,
            "exit_delay_s": 45,
            "code": CODE,
        },
    ]
    assert fake_hub.alarm.code == CODE
    await wait_for(hass, lambda: panel_id(hass, config_entry) is not None)
    entity_id = panel_id(hass, config_entry)
    await wait_for(hass, lambda: hass.states.get(entity_id) is not None)
    assert hass.states.get(entity_id).attributes["code_arm_required"] is True
    assert hass.states.get(entity_id).attributes["exit_delay"] == 45
    # Not stored in the entry, never on the event bus or in a state.
    assert CODE not in repr(config_entry.options) + repr(config_entry.data)
    assert not [e for e in calls if CODE in repr(e.data)]
    assert CODE not in repr(hass.states.async_all())

    # Removing the code disables the panel: the entity goes.
    result = await _options_menu(hass, config_entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "alarm_panel"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {**form, "clear_code": True, "arm_requires_code": True, "exit_delay_s": 45},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert alarm_requests(fake_hub)[-1] == {"type": "alarm/config", "code": None}
    await wait_for(hass, lambda: panel_id(hass, config_entry) is None)
    assert fake_hub.alarm.record()["code_set"] is False
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_alarm_set_on_a_disabled_panel_says_so(
    hass: HomeAssistant, panel_hub: FakeHub, setup_entry: MockConfigEntry
) -> None:
    """The hub disabled meanwhile (its event not read yet): its refusal is explained."""
    entity_id = panel_id(hass, setup_entry)
    panel_hub.alarm.panel["enabled"] = False
    with pytest.raises(HomeAssistantError) as err:
        await call(hass, "alarm_arm_away", entity_id)
    assert err.value.translation_key == "alarm_not_enabled"


@pytest.fixture
def quick_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """`alarm/get` times out and is asked again within a test's patience."""
    monkeypatch.setattr(alarm, "READ_TIMEOUT", 0.2, raising=False)
    monkeypatch.setattr(alarm, "RETRY_MIN", 0.5, raising=False)


async def test_a_failed_read_at_setup_keeps_the_entity_and_recovers(
    hass: HomeAssistant, panel_hub: FakeHub, config_entry: MockConfigEntry, quick_reads: None
) -> None:
    """`alarm/get` timed out (the connection up): unknown, not disabled."""
    config_entry.add_to_hass(hass)
    reg = er.async_get(hass)
    entity_id = reg.async_get_or_create(
        "alarm_control_panel",
        DOMAIN,
        f"{config_entry.entry_id}_alarm_panel",
        config_entry=config_entry,
    ).entity_id
    panel_hub.alarm_silent = 1
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert panel_id(hass, config_entry) == entity_id
    assert hass.states.get(entity_id).state == STATE_UNAVAILABLE
    # Asked again: the panel's state.
    await wait_for(hass, lambda: hass.states.get(entity_id).state == "disarmed")
    assert len(panel_hub.calls("alarm/get")) == 2
    assert panel_id(hass, config_entry) == entity_id
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_a_failed_read_on_reconnect_shows_unavailable_then_the_fresh_state(
    hass: HomeAssistant, panel_hub: FakeHub, setup_entry: MockConfigEntry, quick_reads: None
) -> None:
    """Disarmed by a keypad while Home Assistant was away: never shown armed meanwhile."""
    entity_id = panel_id(hass, setup_entry)
    await panel_hub.push_alarm(state="armed_away")
    await wait_for(hass, lambda: hass.states.get(entity_id).state == "armed_away")
    states: list[str] = []
    hass.bus.async_listen(
        "state_changed",
        lambda e: (
            states.append(e.data["new_state"].state) if e.data["entity_id"] == entity_id else None
        ),
    )
    panel_hub.alarm_silent = 1
    panel_hub.alarm.panel["state"] = "disarmed"
    await panel_hub.drop()
    await wait_for(hass, lambda: len(panel_hub.calls("alarm/get")) == 2)
    await wait_for(hass, lambda: hass.states.get(entity_id).state == "disarmed")
    assert len(panel_hub.calls("alarm/get")) == 3
    assert states[-1] == "disarmed"
    assert "armed_away" not in states, states
    assert STATE_UNAVAILABLE in states


@pytest.mark.parametrize("refuses", [False, True], ids=["hub-0.7.3", "later-hubs"])
async def test_arming_is_refused_in_alarm_or_its_entry_delay(
    hass: HomeAssistant, panel_hub: FakeHub, setup_entry: MockConfigEntry, refuses: bool
) -> None:
    """As a keypad's Arm (not ready): not even asked of the hub; disarming gets out."""
    panel_hub.alarm.refuses_not_ready = refuses
    entity_id = panel_id(hass, setup_entry)
    for state in ("pending", "triggered"):
        await panel_hub.push_alarm(state=state)
        await wait_for(hass, lambda s=state: hass.states.get(entity_id).state == s)
        for service in ("alarm_arm_away", "alarm_arm_home", "alarm_arm_night"):
            with pytest.raises(ServiceValidationError) as err:
                await call(hass, service, entity_id, CODE)
            assert err.value.translation_key == "alarm_not_ready"
    assert [r["type"] for r in alarm_requests(panel_hub)] == ["alarm/get"]
    assert panel_hub.alarm.panel["state"] == "triggered"
    await call(hass, "alarm_disarm", entity_id, CODE)
    await call(hass, "alarm_arm_away", entity_id)
    assert hass.states.get(entity_id).state == AlarmControlPanelState.ARMED_AWAY


async def test_the_hubs_not_ready_is_explained(
    hass: HomeAssistant, panel_hub: FakeHub, setup_entry: MockConfigEntry
) -> None:
    """In alarm on the hub before its event arrived: the hub's refusal (after 0.7.3)."""
    entity_id = panel_id(hass, setup_entry)
    panel_hub.alarm.panel["state"] = "triggered"
    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "alarm_arm_away", entity_id)
    assert err.value.translation_key == "alarm_not_ready"


async def test_an_answer_older_than_an_event_is_dropped(
    hass: HomeAssistant, panel_hub: FakeHub, setup_entry: MockConfigEntry
) -> None:
    """`alarm/get`'s answer read before a newer `alarm_panel` event, applied after it."""
    entity_id = panel_id(hass, setup_entry)
    hub = setup_entry.runtime_data
    client = hub.client
    ws = client._ws
    send = ws.send_str
    held: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    async def hold_alarm_get(data: str, *args, **kwargs) -> None:
        frame = json.loads(data)
        if frame.get("type") == "alarm/get" and not held.done():
            held.set_result(frame["id"])
            return
        await send(data, *args, **kwargs)

    ws.send_str = hold_alarm_get
    read = asyncio.ensure_future(hub.alarm.async_connected(client))
    rid = await held
    record = panel_hub.alarm.record()
    (sub,) = client._subscriptions
    # The reader takes both frames before the read resumes: the answer
    # (pending), then the event of the alarm that followed.
    client._dispatch(
        {
            "type": "result",
            "id": rid,
            "success": True,
            "result": {**record, "state": "pending", "seconds_remaining": 20},
        }
    )
    client._dispatch(
        {
            "type": "event",
            "id": sub,
            "seq": 999,
            "event": {"topic": "alarm_panel", **record, "state": "triggered", "alarm": "burglar"},
        }
    )
    await read
    await hass.async_block_till_done()
    ws.send_str = send
    assert hass.states.get(entity_id).state == AlarmControlPanelState.TRIGGERED
    assert hub.alarm.record["state"] == "triggered"
