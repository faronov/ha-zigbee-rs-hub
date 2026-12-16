"""Config flow: user step, errors, duplicates, reauth, reconfigure."""

from __future__ import annotations

import socket

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.zigbee_rs_hub import config_flow
from custom_components.zigbee_rs_hub.const import CONF_PATH, DOMAIN
from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.hassio import HassioServiceInfo

from .fake_hub import COORDINATOR_IEEE, TOKEN, FakeHub


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _start(hass: HomeAssistant) -> dict:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    return result


async def test_user_flow_creates_entry(hass: HomeAssistant, fake_hub: FakeHub) -> None:
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: " 127.0.0.1 ", CONF_PORT: fake_hub.port, CONF_TOKEN: TOKEN},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "zigbee-rs hub (127.0.0.1)"
    assert result["data"] == {
        CONF_HOST: "127.0.0.1",
        CONF_PORT: fake_hub.port,
        CONF_TOKEN: TOKEN,
        CONF_PATH: "/api",
    }
    assert result["result"].unique_id == COORDINATOR_IEEE
    await hass.async_block_till_done()
    await hass.config_entries.async_unload(result["result"].entry_id)


async def test_user_flow_without_hub_info(hass: HomeAssistant, fake_hub: FakeHub) -> None:
    """Hubs before `hub/info` are identified by their address."""
    fake_hub.hub_info = False
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: "127.0.0.1", CONF_PORT: fake_hub.port, CONF_TOKEN: TOKEN},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == f"127.0.0.1:{fake_hub.port}"
    await hass.async_block_till_done()
    await hass.config_entries.async_unload(result["result"].entry_id)


async def test_user_flow_errors_then_success(hass: HomeAssistant, fake_hub: FakeHub) -> None:
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: "127.0.0.1", CONF_PORT: fake_hub.port, CONF_TOKEN: "wrong"},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: "127.0.0.1", CONF_PORT: _free_port(), CONF_TOKEN: TOKEN},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: "127.0.0.1", CONF_PORT: fake_hub.port, CONF_TOKEN: TOKEN},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    await hass.config_entries.async_unload(result["result"].entry_id)


async def test_user_flow_refuses_a_hub_api_major_it_does_not_speak(
    hass: HomeAssistant, fake_hub: FakeHub
) -> None:
    fake_hub.api_version = "2.0"
    result = await _start(hass)
    data = {CONF_HOST: "127.0.0.1", CONF_PORT: fake_hub.port, CONF_TOKEN: TOKEN}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], data)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "unsupported_api"}

    fake_hub.api_version = "1.11"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], data)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    await hass.config_entries.async_unload(result["result"].entry_id)


async def test_user_flow_already_configured_updates_address(
    hass: HomeAssistant, fake_hub: FakeHub
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="zigbee-rs hub (10.0.0.9)",
        unique_id=COORDINATOR_IEEE,
        data={CONF_HOST: "10.0.0.9", CONF_PORT: 80, CONF_TOKEN: TOKEN, CONF_PATH: "/api"},
    )
    entry.add_to_hass(hass)
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: "127.0.0.1", CONF_PORT: fake_hub.port, CONF_TOKEN: TOKEN},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == "127.0.0.1"
    assert entry.data[CONF_PORT] == fake_hub.port
    # The default title follows the address.
    assert entry.title == "zigbee-rs hub (127.0.0.1)"


def _addon(config: dict) -> HassioServiceInfo:
    return HassioServiceInfo(
        config=config, name="zigbee-rs hub", slug="a0d7b954_zigbee_rs_hub", uuid="1234"
    )


async def _discover(hass: HomeAssistant, config: dict) -> dict:
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_HASSIO}, data=_addon(config)
    )


async def test_addon_discovery_creates_entry(hass: HomeAssistant, fake_hub: FakeHub) -> None:
    """The zigbee-rs hub add-on's discovery: a confirmation, then the entry."""
    config = {
        CONF_HOST: "127.0.0.1",
        CONF_PORT: fake_hub.port,
        CONF_PATH: "/api",
        CONF_TOKEN: TOKEN,
    }
    result = await _discover(hass, config)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "hassio_confirm"
    assert result["description_placeholders"] == {"addon": "zigbee-rs hub"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "zigbee-rs hub"
    assert result["data"] == config
    assert result["result"].unique_id == COORDINATOR_IEEE
    await hass.async_block_till_done()
    await hass.config_entries.async_unload(result["result"].entry_id)


async def test_addon_discovery_updates_the_entry_or_aborts(
    hass: HomeAssistant, fake_hub: FakeHub
) -> None:
    """A hub already set up takes the add-on's address and token; a token the
    hub refuses, an unreachable hub or a message without the token abort."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Attic hub",
        unique_id=COORDINATOR_IEEE,
        data={CONF_HOST: "10.0.0.9", CONF_PORT: 80, CONF_TOKEN: "old", CONF_PATH: "/api"},
    )
    entry.add_to_hass(hass)
    config = {CONF_HOST: "127.0.0.1", CONF_PORT: fake_hub.port, CONF_TOKEN: TOKEN}
    result = await _discover(hass, config)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data == {**config, CONF_PATH: "/api"}
    assert entry.title == "Attic hub", "a title the user gave stays"

    for bad, reason in [
        ({**config, CONF_TOKEN: "wrong"}, "invalid_auth"),
        ({**config, CONF_PORT: _free_port()}, "cannot_connect"),
        ({CONF_HOST: "127.0.0.1", CONF_PORT: fake_hub.port}, "invalid_discovery_info"),
    ]:
        result = await _discover(hass, bad)
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == reason


@pytest.fixture
def ready_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """The discovery asks for the coordinator's IEEE for 0.5 s, every 0.05 s."""
    monkeypatch.setattr(config_flow, "DISCOVERY_READY_WAIT", 0.5)
    monkeypatch.setattr(config_flow, "DISCOVERY_READY_POLL", 0.05)


async def test_addon_discovery_waits_for_the_radio(
    hass: HomeAssistant, fake_hub: FakeHub, ready_wait: None
) -> None:
    """A hub whose radio is coming up (no coordinator IEEE yet) is asked
    again until it knows the IEEE: then offered as usual."""
    fake_hub.coordinator_ieee = None
    asked = len(fake_hub.calls("hub/info"))
    hass.loop.call_later(0.2, setattr, fake_hub, "coordinator_ieee", COORDINATOR_IEEE)
    config = {CONF_HOST: "127.0.0.1", CONF_PORT: fake_hub.port, CONF_TOKEN: TOKEN}
    result = await _discover(hass, config)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "hassio_confirm"
    assert len(fake_hub.calls("hub/info")) - asked > 1
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == COORDINATOR_IEEE
    await hass.async_block_till_done()
    await hass.config_entries.async_unload(result["result"].entry_id)


async def test_addon_discovery_before_the_radio_is_up(
    hass: HomeAssistant, fake_hub: FakeHub, ready_wait: None
) -> None:
    """A hub that does not know its coordinator's IEEE within the wait (its
    radio is not up) adds no entry: an entry for its address is this hub
    and takes the add-on's port, path and token, else the discovery waits
    for the next start."""
    fake_hub.coordinator_ieee = None
    config = {CONF_HOST: "127.0.0.1", CONF_PORT: fake_hub.port, CONF_TOKEN: TOKEN}

    # No entry for its address (another hub's is not this one): aborted
    # after the wait, nothing added or changed.
    other = MockConfigEntry(
        domain=DOMAIN,
        unique_id="00124b0000000099",
        data={CONF_HOST: "10.0.0.9", CONF_PORT: 80, CONF_TOKEN: "other", CONF_PATH: "/api"},
    )
    other.add_to_hass(hass)
    t0 = hass.loop.time()
    result = await _discover(hass, config)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_ready"
    assert hass.loop.time() - t0 >= 0.5
    assert hass.config_entries.async_entries(DOMAIN) == [other]
    assert other.data[CONF_TOKEN] == "other"

    # The hub set up already (with its IEEE): no new flow; the entry takes
    # the add-on's port, path and token.
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=COORDINATOR_IEEE,
        data={CONF_HOST: "127.0.0.1", CONF_PORT: 80, CONF_TOKEN: "old", CONF_PATH: "/x"},
    )
    entry.add_to_hass(hass)
    result = await _discover(hass, config)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert not hass.config_entries.flow.async_progress()
    assert hass.config_entries.async_entries(DOMAIN) == [other, entry]
    assert entry.data == {**config, CONF_PATH: "/api"}
    assert entry.unique_id == COORDINATOR_IEEE

    # Once the IEEE is known: matched by it as usual.
    fake_hub.coordinator_ieee = COORDINATOR_IEEE
    result = await _discover(hass, config)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data == {**config, CONF_PATH: "/api"}


async def test_addon_discovery_of_a_hub_added_by_address(
    hass: HomeAssistant, fake_hub: FakeHub
) -> None:
    """An entry added by hand before the hub knew its IEEE (unique ID
    `host:port`) is the add-on's hub too: no second entry, and it takes the
    add-on's token and path."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="127.0.0.1:80",
        data={CONF_HOST: "127.0.0.1", CONF_PORT: 80, CONF_TOKEN: "old"},
    )
    entry.add_to_hass(hass)
    config = {CONF_HOST: "127.0.0.1", CONF_PORT: fake_hub.port, CONF_TOKEN: TOKEN}
    result = await _discover(hass, config)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert entry.data == {**config, CONF_PATH: "/api"}


async def test_reauth(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry
) -> None:
    """A changed token on the hub starts reauth; the new token is stored."""
    fake_hub.token = "rotated"
    config_entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is config_entries.ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert len(flows) == 1
    assert flows[0]["step_id"] == "reauth_confirm"

    result = await hass.config_entries.flow.async_configure(
        flows[0]["flow_id"], {CONF_TOKEN: "still-wrong"}
    )
    assert result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(
        flows[0]["flow_id"], {CONF_TOKEN: "rotated"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert config_entry.data[CONF_TOKEN] == "rotated"
    await hass.async_block_till_done()
    assert config_entry.state is config_entries.ConfigEntryState.LOADED
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_reconfigure(
    hass: HomeAssistant, fake_hub: FakeHub, setup_entry: MockConfigEntry
) -> None:
    other = FakeHub()
    await other.start()
    hass.config_entries.async_update_entry(setup_entry, title="zigbee-rs hub (10.0.0.9)")
    try:
        result = await setup_entry.start_reconfigure_flow(hass)
        assert result["step_id"] == "reconfigure"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_HOST: "127.0.0.1", CONF_PORT: other.port, CONF_TOKEN: TOKEN},
        )
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "reconfigure_successful"
        assert setup_entry.data[CONF_PORT] == other.port
        # A default title follows the address (one of an earlier address).
        assert setup_entry.title == "zigbee-rs hub (127.0.0.1)"
        await hass.async_block_till_done()
        assert other.connections == 2  # probe + set-up
    finally:
        await hass.config_entries.async_unload(setup_entry.entry_id)
        await other.stop()
