"""End to end against the real API server: `hubctl --sim serve`.

Runs when `HUBCTL` names a hubctl binary (CI builds one from a zigbee-rs-hub
checkout); skipped otherwise. The catalog test also needs `zdefc` and the
hub's `definitions/examples` (`HUB_REPO`, by default the checkout hubctl was
built in). `HUBCTL_BACKEND=ezsp` runs the hub on the EZSP backend's simulated NCP
(`hubctl --backend ezsp --sim`) instead of the ZRHP one.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
import itertools
import json
import os
from pathlib import Path
import re
import socket
import time

import aiohttp
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_mock_service,
)

from custom_components.zigbee_rs_hub import async_remove_config_entry_device, const
from custom_components.zigbee_rs_hub.api import API_ALARM, api_has
from custom_components.zigbee_rs_hub.const import CONF_PATH, DOMAIN, EVENT_ACTION, EVENT_HUB
from custom_components.zigbee_rs_hub.hub import RemovalIncomplete, find_device
from homeassistant.components.device_automation import (
    DeviceAutomationType,
    async_get_device_automations,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN, STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.setup import async_setup_component

from .fake_hub import ReleaseServer

HUBCTL = os.environ.get("HUBCTL")
# zdefc builds the test catalog release (next to hubctl by default).
ZDEFC = os.environ.get("ZDEFC") or (str(Path(HUBCTL).with_name("zdefc")) if HUBCTL else None)
# The zigbee-rs-hub checkout (<hub>/target/debug/hubctl by default): the test
# catalog is built from its example definitions.
HUB_REPO = os.environ.get("HUB_REPO") or (
    str(Path(HUBCTL).resolve().parents[2]) if HUBCTL else None
)
EXAMPLES = Path(HUB_REPO) / "definitions" / "examples" if HUB_REPO else None
BACKEND = os.environ.get("HUBCTL_BACKEND", "zrhp")
# The simulated NCP's IEEE address and the stack it names, per backend.
SIM_COORDINATOR_IEEE, SIM_STACK = {
    "zrhp": ("020100000000515a", "sim-ncp "),
    "ezsp": ("000b57fffe123456", "EmberZNet "),
    "znp": ("00124b00a1b2c3d4", "Z-Stack ZNP "),
}[BACKEND]

pytestmark = pytest.mark.skipif(not HUBCTL, reason="HUBCTL is not set")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Hubctl:
    """`hubctl --sim serve` as a subprocess."""

    def __init__(self, port: int, *extra: str) -> None:
        self.port = port
        self.extra = extra
        self.proc: asyncio.subprocess.Process | None = None

    async def start(self, ready: bool = False) -> None:
        """Until the API accepts connections; `ready`: and the hub knows its
        coordinator (the first NCP session is up), which the config flow's
        unique ID needs. The EZSP backend's session comes up after the API
        listens."""
        assert HUBCTL
        self.proc = await asyncio.create_subprocess_exec(
            HUBCTL,
            "--backend",
            BACKEND,
            "--sim",
            "serve",
            "--listen",
            f"127.0.0.1:{self.port}",
            "--token",
            "e2e",
            *self.extra,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        async with asyncio.timeout(30):
            while True:
                try:
                    _, writer = await asyncio.open_connection("127.0.0.1", self.port)
                except OSError:
                    await asyncio.sleep(0.1)
                    continue
                writer.close()
                await writer.wait_closed()
                break
            if ready:
                await self._coordinator_known()

    async def _coordinator_known(self) -> None:
        async with (
            aiohttp.ClientSession() as session,
            session.ws_connect(f"http://127.0.0.1:{self.port}/api") as ws,
        ):
            await ws.send_json({"type": "auth", "token": "e2e"})
            for i in itertools.count(1):
                await ws.send_json({"id": i, "type": "hub/info"})
                while (msg := await ws.receive_json()).get("id") != i:
                    pass
                if msg["result"].get("coordinator_ieee"):
                    return
                await asyncio.sleep(0.05)

    async def stop(self) -> None:
        if self.proc is not None and self.proc.returncode is None:
            self.proc.terminate()
            await self.proc.wait()
        self.proc = None


@pytest.fixture
async def hubctl() -> AsyncGenerator[Hubctl]:
    server = Hubctl(_free_port())
    await server.start(ready=True)
    yield server
    await server.stop()


async def _wait(hass: HomeAssistant, cond, timeout: float = 20.0) -> None:
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.05)
            await hass.async_block_till_done()


async def network_up(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """The ZRHP simulator starts without a network (hubs from API 1.15 on refuse
    Permit join then), the others with one that comes up with their session."""
    hub = entry.runtime_data
    await hub.async_refresh_network()
    if BACKEND == "zrhp" and hub.network.get("state") != "up":
        async with asyncio.timeout(20):
            while hub.network.get("session", "ready") != "ready":
                await asyncio.sleep(0.05)
                await hub.async_refresh_network()
        await hub.async_request("network/form", timeout=60, confirm="RESET", channel=15)
        await hub.async_refresh_network()
    await _wait(hass, lambda: hub.network.get("state") == "up")


async def test_hubctl_sim(hass: HomeAssistant, hubctl: Hubctl) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: "127.0.0.1", CONF_PORT: hubctl.port, CONF_TOKEN: "e2e"},
    )
    assert result["type"] == "create_entry"
    entry: MockConfigEntry = result["result"]
    assert entry.unique_id == SIM_COORDINATOR_IEEE
    assert entry.data[CONF_PATH] == "/api"
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    hub_dev = find_device(dr.async_get(hass), (DOMAIN, f"hub_{entry.entry_id}"), entry.entry_id)
    # `hubctl` names itself without a version; `hub/info` has it since API 1.20.
    has_version = api_has(entry.runtime_data.info.get("api_version"), (1, 20))
    model = (r"Hub \d[\d.]+ · " if has_version else "") + re.escape(SIM_STACK) + r"[\d.]+"
    assert re.fullmatch(model, hub_dev.model), hub_dev.model
    assert hub_dev.serial_number == SIM_COORDINATOR_IEEE
    connected = er.async_get(hass).async_get_entity_id(
        "binary_sensor", DOMAIN, f"{entry.entry_id}_connected"
    )
    assert hass.states.get(connected).state == STATE_ON

    await network_up(hass, entry)
    await hass.services.async_call(DOMAIN, "permit_join", {"duration": 30}, blocking=True)
    # API 1.1: the network topic reports the open window.
    reg = er.async_get(hass)
    permit = reg.async_get_entity_id("binary_sensor", DOMAIN, f"{entry.entry_id}_permit_join_open")
    assert permit is not None
    await _wait(hass, lambda: hass.states.get(permit).state == STATE_ON)
    assert reg.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_network_state")

    # The hub process restarts: unavailable, then reconnected.
    await hubctl.stop()
    await _wait(hass, lambda: hass.states.get(connected).state == STATE_OFF)
    await hubctl.start(ready=True)
    await _wait(hass, lambda: hass.states.get(connected).state == STATE_ON)
    await network_up(hass, entry)
    await hass.services.async_call(DOMAIN, "permit_join", {"duration": 0}, blocking=True)
    await _wait(hass, lambda: hass.states.get(permit).state == STATE_OFF)

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def _run(*args: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    out, _ = await proc.communicate()
    assert proc.returncode == 0, out.decode()
    return out.decode()


@pytest.mark.skipif(not ZDEFC or not Path(ZDEFC).exists(), reason="no zdefc binary")
@pytest.mark.skipif(not EXAMPLES or not EXAMPLES.is_dir(), reason="no hub definitions (HUB_REPO)")
async def test_hubctl_catalog_update(hass: HomeAssistant, tmp_path: Path) -> None:
    """A signed release built by zdefc, served over HTTP, installed through HA."""
    assert ZDEFC
    assert EXAMPLES
    key = tmp_path / "test.key"
    await _run(ZDEFC, "bank", "keygen", "-o", str(key))
    out = await _run(ZDEFC, "bank", "pubkey", "--key", str(key))
    pubkey = next(line.split()[-1] for line in out.splitlines() if line.startswith("public key"))
    rel = tmp_path / "release"
    await _run(
        ZDEFC,
        "bank",
        "build",
        "-o",
        str(rel),
        "--key",
        str(key),
        "--date",
        "20261121",
        "--serial",
        "3",
        "--name",
        "bank-4m.zdb",
        str(EXAMPLES),
    )
    release = ReleaseServer({p.name: p.read_bytes() for p in rel.iterdir() if p.is_file()})
    await release.start()
    hub = Hubctl(_free_port(), "--catalog-key", pubkey)
    await hub.start()
    try:
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="hubctl",
            data={
                CONF_HOST: "127.0.0.1",
                CONF_PORT: hub.port,
                CONF_TOKEN: "e2e",
                CONF_PATH: "/api",
            },
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        sensor = er.async_get(hass).async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_catalog_version"
        )
        assert sensor is not None
        assert hass.states.get(sensor).state == "none"

        await entry.runtime_data.async_request("catalog/config", base_url=release.base_url)
        await hass.services.async_call(
            DOMAIN, "update_catalog", {"config_entry_id": entry.entry_id}, blocking=True
        )
        await hass.async_block_till_done()
        assert release.requests[:2] == ["manifest.cose", "bank-4m.zdb"]
        assert hass.states.get(sensor).state == "20261121.3"
        status = await entry.runtime_data.async_request("catalog/status")
        assert status["installed"]["definitions"] > 0
        assert status["wants"] == {"bank": None, "web": None}

        # A second run: the same manifest, nothing to install.
        await hass.services.async_call(DOMAIN, "update_catalog", {}, blocking=True)
        assert release.requests.count("bank-4m.zdb") == 1

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    finally:
        await hub.stop()
        await release.stop()


PLUG1 = "zb:5a52530000000001:1:switch"
PLUG2 = "zb:5a52530000000002:1:switch"


async def test_hubctl_automations(hass: HomeAssistant) -> None:
    """A hub automation on simulated plugs, its switch and run button in HA."""
    hub = Hubctl(_free_port(), "--sim-devices")
    await hub.start()
    try:
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="hubctl",
            data={
                CONF_HOST: "127.0.0.1",
                CONF_PORT: hub.port,
                CONF_TOKEN: "e2e",
                CONF_PATH: "/api",
            },
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        reg = er.async_get(hass)
        await _wait(hass, lambda: reg.async_get_entity_id("switch", DOMAIN, PLUG2) is not None)
        plug1 = reg.async_get_entity_id("switch", DOMAIN, PLUG1)
        plug2 = reg.async_get_entity_id("switch", DOMAIN, PLUG2)
        await _wait(hass, lambda: hass.states.get(plug2).state == STATE_OFF)

        # Plug 2 follows plug 1, on the hub.
        await entry.runtime_data.async_request(
            "automations/create",
            rule={
                "id": "follow",
                "name": "Follow",
                "triggers": [{"type": "state", "uid": PLUG1, "op": "changed"}],
                "actions": [{"type": "command", "uid": PLUG2, "command": "toggle"}],
            },
        )
        uid = f"{entry.entry_id}_automation_follow"
        await _wait(hass, lambda: reg.async_get_entity_id("switch", DOMAIN, uid) is not None)
        auto = reg.async_get_entity_id("switch", DOMAIN, uid)
        await _wait(hass, lambda: (s := hass.states.get(auto)) is not None and s.state == STATE_ON)
        await hass.services.async_call("switch", "turn_on", {"entity_id": plug1}, blocking=True)
        await _wait(hass, lambda: hass.states.get(plug2).state == STATE_ON)
        await _wait(hass, lambda: hass.states.get(auto).attributes["last_result"] == "done")

        # Disabled from HA: plug 2 stays.
        await hass.services.async_call("switch", "turn_off", {"entity_id": auto}, blocking=True)
        listed = await entry.runtime_data.async_request("automations/get", automation="follow")
        assert listed["enabled"] is False
        await hass.services.async_call("switch", "turn_off", {"entity_id": plug1}, blocking=True)
        await _wait(hass, lambda: hass.states.get(plug1).state == STATE_OFF)
        await asyncio.sleep(0.5)
        assert hass.states.get(plug2).state == STATE_ON

        # The run button: a test run toggles plug 2 even while disabled.
        run = reg.async_get_entity_id("button", DOMAIN, f"{uid}_run")
        await hass.services.async_call("button", "press", {"entity_id": run}, blocking=True)
        await _wait(hass, lambda: hass.states.get(plug2).state == STATE_OFF)

        await entry.runtime_data.async_request("automations/delete", automation="follow")
        await _wait(hass, lambda: reg.async_get_entity_id("switch", DOMAIN, uid) is None)

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    finally:
        await hub.stop()


# `--sim-z2m-devices` (ZRHP backend only): a sensor, a light, a plug and a
# remote that presses a button every 10 s.
Z2M_SENSOR = "zb:00158d0001000001"
Z2M_LIGHT = "zb:00158d0001000002"
Z2M_PLUG = "zb:00158d0001000003"
Z2M_REMOTE = "zb:00158d0001000004"
z2m_devices = pytest.mark.skipif(BACKEND != "zrhp", reason="--sim-z2m-devices is ZRHP only")


async def _z2m_entry(hass: HomeAssistant, hub: Hubctl) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="hubctl",
        data={CONF_HOST: "127.0.0.1", CONF_PORT: hub.port, CONF_TOKEN: "e2e", CONF_PATH: "/api"},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await _wait(
        hass,
        lambda: all(
            entry.runtime_data.devices.get(d, {}).get("interview") == "complete"
            for d in (Z2M_SENSOR, Z2M_LIGHT, Z2M_PLUG, Z2M_REMOTE)
        ),
    )
    return entry


@z2m_devices
async def test_hubctl_device_triggers_and_events(hass: HomeAssistant) -> None:
    """The remote's presses as device triggers; interview and removal events."""
    hub = Hubctl(_free_port(), "--sim-z2m-devices")
    await hub.start()
    try:
        entry = await _z2m_entry(hass, hub)
        reg = dr.async_get(hass)
        remote = find_device(reg, (DOMAIN, Z2M_REMOTE), entry.entry_id)
        triggers = await async_get_device_automations(
            hass, DeviceAutomationType.TRIGGER, [remote.id]
        )
        ours = {(t["type"], t["subtype"]) for t in triggers[remote.id] if t["domain"] == DOMAIN}
        presses = {"toggle", "on", "brightness_step_up", "off"}
        assert {(p, "action") for p in presses} <= ours

        calls = async_mock_service(hass, "test", "automation")
        assert await async_setup_component(
            hass,
            "automation",
            {
                "automation": {
                    "triggers": [
                        {
                            "trigger": "device",
                            "domain": DOMAIN,
                            "device_id": remote.id,
                            "type": press,
                            "subtype": "action",
                        }
                        for press in sorted(presses)
                    ],
                    "actions": [
                        {
                            "action": "test.automation",
                            "data": {"type": "{{ trigger.event.data.type }}"},
                        }
                    ],
                }
            },
        )
        await _wait(hass, lambda: len(calls) >= 1, timeout=30)
        assert calls[0].data["type"] in presses

        events = async_capture_events(hass, EVENT_HUB)

        def kinds(device: str) -> list[str]:
            return [e.data["type"] for e in events if e.data["device"] == device]

        plug = find_device(reg, (DOMAIN, Z2M_PLUG), entry.entry_id)
        await hass.services.async_call(
            DOMAIN, "reinterview_device", {"device_id": plug.id}, blocking=True
        )
        await _wait(hass, lambda: "interview_complete" in kinds(Z2M_PLUG))
        assert kinds(Z2M_PLUG)[:2] == ["interview_started", "interview_complete"]
        assert all(e.data["device_id"] == plug.id for e in events)

        light = find_device(reg, (DOMAIN, Z2M_LIGHT), entry.entry_id)
        await entry.runtime_data.async_request("devices/remove", device=Z2M_LIGHT, force=True)
        await _wait(hass, lambda: kinds(Z2M_LIGHT) == ["device_removed"])
        assert (
            next(e for e in events if e.data["device"] == Z2M_LIGHT).data["device_id"] == light.id
        )
        assert find_device(reg, (DOMAIN, Z2M_LIGHT), entry.entry_id) is None

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    finally:
        await hub.stop()


async def _delete_device(hass: HomeAssistant, entry: MockConfigEntry, dev: str) -> bool:
    """HA's "Delete device", as its websocket command does it."""
    reg = dr.async_get(hass)
    ha_dev = find_device(reg, (DOMAIN, dev), entry.entry_id)
    assert ha_dev is not None, dev
    removed = await async_remove_config_entry_device(hass, entry, ha_dev)
    if removed and reg.async_get(ha_dev.id):
        reg.async_remove_device(ha_dev.id)
    return removed


async def test_hubctl_delete_device(hass: HomeAssistant) -> None:
    """Delete device of a mains device, which confirms its leave: removed at
    once, on every hub (since API 1.6 once the device confirmed)."""
    hub = Hubctl(_free_port(), "--sim-devices")
    await hub.start()
    try:
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="hubctl",
            data={
                CONF_HOST: "127.0.0.1",
                CONF_PORT: hub.port,
                CONF_TOKEN: "e2e",
                CONF_PATH: "/api",
            },
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        plug = PLUG2.rsplit(":", 2)[0]
        await _wait(
            hass, lambda: entry.runtime_data.devices.get(plug, {}).get("interview") == "complete"
        )
        assert await _delete_device(hass, entry, plug)
        assert find_device(dr.async_get(hass), (DOMAIN, plug), entry.entry_id) is None
        listed = await entry.runtime_data.async_request("devices/list")
        assert plug not in {d["id"] for d in listed}
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    finally:
        await hub.stop()


async def test_hubctl_device_moves_between_two_hubs(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two hubs list the same plugs: only a join, as each backend reports it, moves one."""
    monkeypatch.setattr(const, "TWO_HUBS_DELAY", 0.1)
    hubs = [Hubctl(_free_port(), "--sim-devices") for _ in range(2)]
    plug = PLUG2.rsplit(":", 2)[0]
    try:
        entries = []
        for hub in hubs:
            await hub.start()
            entry = MockConfigEntry(
                domain=DOMAIN,
                title=f"hubctl {hub.port}",
                data={
                    CONF_HOST: "127.0.0.1",
                    CONF_PORT: hub.port,
                    CONF_TOKEN: "e2e",
                    CONF_PATH: "/api",
                },
            )
            entry.add_to_hass(hass)
            if entry.state is ConfigEntryState.NOT_LOADED:
                await hass.config_entries.async_setup(entry.entry_id)
            await _wait(
                hass,
                lambda e=entry: (
                    e.runtime_data.devices.get(plug, {}).get("interview") == "complete"
                    and PLUG2 in e.runtime_data.entities
                ),
            )
            entries.append(entry)
        first, second = entries

        def owner() -> MockConfigEntry | None:
            ent = er.async_get(hass).async_get_entity_id("switch", DOMAIN, PLUG2)
            found = er.async_get(hass).async_get(ent) if ent else None
            state = hass.states.get(ent) if ent else None
            if found is None or state is None or state.attributes.get("restored"):
                return None
            return next(e for e in entries if e.entry_id == found.config_entry_id)

        def asked() -> bool:
            return any("two_hubs" in i.issue_id for i in ir.async_get(hass).issues.values())

        # The simulated devices are in the radios' lists: nobody saw them join.
        await _wait(hass, asked)
        assert owner() is first

        if api_has(second.runtime_data.info.get("api_version"), (1, 4)):  # `device_network`
            join = {
                "device": plug,
                "how": "secured",
                "nwk": second.runtime_data.devices[plug]["nwk"],
            }
            await second.runtime_data.async_request("sim/join", **join, denied=True)
            await asyncio.sleep(0.5)
            await hass.async_block_till_done()
            assert owner() is first
            for entry in (second, first, second):  # each still lists it
                await entry.runtime_data.async_request("sim/join", **join)
                await _wait(hass, lambda e=entry: owner() is e)
                switch = er.async_get(hass).async_get_entity_id("switch", DOMAIN, PLUG2)
                await hass.services.async_call(
                    "switch", "toggle", {"entity_id": switch}, blocking=True
                )
        for entry in entries:
            await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    finally:
        for hub in hubs:
            await hub.stop()


@z2m_devices
async def test_hubctl_sleeping_device_removal(hass: HomeAssistant) -> None:
    """Delete device of the remote, a sleeping end device: since API 1.6 the
    hub sends the leave request when it wakes up (its next press, every 10 s)
    and removes it once it confirms; HA keeps it meanwhile with a repair
    issue, then removes it. Older hubs remove it at once."""
    started = time.time()
    hub = Hubctl(_free_port(), "--sim-z2m-devices")
    await hub.start()
    try:
        entry = await _z2m_entry(hass, hub)
        reg = dr.async_get(hass)
        waits = entry.runtime_data.supports_removal_wait
        pending = f"removal_pending_{entry.entry_id}_{Z2M_REMOTE.replace(':', '_')}"
        if not waits:
            assert await _delete_device(hass, entry, Z2M_REMOTE)
        else:
            # Asleep: the hub counts it awake for 30 s after its join and
            # 5 s after each frame; the next press comes 10 s after one.
            presses = async_capture_events(hass, EVENT_ACTION)

            def pressed_late() -> bool:
                return any(
                    e.data["device"] == Z2M_REMOTE and e.time_fired_timestamp > started + 31
                    for e in presses
                )

            await _wait(hass, pressed_late, 45)
            await asyncio.sleep(6)
            with pytest.raises(RemovalIncomplete) as err:
                await _delete_device(hass, entry, Z2M_REMOTE)
            assert err.value.translation_key == "removal_pending"
            assert find_device(reg, (DOMAIN, Z2M_REMOTE), entry.entry_id) is not None
            assert ir.async_get(hass).async_get_issue(DOMAIN, pending) is not None
            assert entry.runtime_data.devices[Z2M_REMOTE]["removal"] == "removing"
        # Its next press: the leave request goes out, it confirms.
        await _wait(
            hass, lambda: find_device(reg, (DOMAIN, Z2M_REMOTE), entry.entry_id) is None, 30
        )
        assert ir.async_get(hass).async_get_issue(DOMAIN, pending) is None

        # The service: force removes at once on every hub.
        light = find_device(reg, (DOMAIN, Z2M_LIGHT), entry.entry_id)
        res = await hass.services.async_call(
            DOMAIN,
            "remove_device",
            {"device_id": light.id, "force": True},
            blocking=True,
            return_response=True,
        )
        assert res["status"] == "removed"
        await _wait(hass, lambda: find_device(reg, (DOMAIN, Z2M_LIGHT), entry.entry_id) is None)

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    finally:
        await hub.stop()


async def _signed_release(tmp_path: Path) -> tuple[str, dict[str, bytes]]:
    """A test catalog release of the hub's example definitions: (public key, files)."""
    assert ZDEFC
    assert EXAMPLES
    key = tmp_path / "test.key"
    await _run(ZDEFC, "bank", "keygen", "-o", str(key))
    out = await _run(ZDEFC, "bank", "pubkey", "--key", str(key))
    pubkey = next(line.split()[-1] for line in out.splitlines() if line.startswith("public key"))
    rel = tmp_path / "release"
    await _run(
        ZDEFC, "bank", "build", "-o", str(rel), "--key", str(key), "--date", "20261121",
        "--serial", "3", "--name", "bank-4m.zdb", str(EXAMPLES),
    )  # fmt: skip
    return pubkey, {p.name: p.read_bytes() for p in rel.iterdir() if p.is_file()}


@z2m_devices
@pytest.mark.skipif(not ZDEFC or not Path(ZDEFC).exists(), reason="no zdefc binary")
@pytest.mark.skipif(not EXAMPLES or not EXAMPLES.is_dir(), reason="no hub definitions (HUB_REPO)")
async def test_hubctl_definition_repairs(hass: HomeAssistant, tmp_path: Path) -> None:
    """A failed catalog update, then the devices the catalog has nothing for."""
    pubkey, files = await _signed_release(tmp_path)
    release = ReleaseServer(files)
    await release.start()
    hub = Hubctl(_free_port(), "--sim-z2m-devices", "--catalog-key", pubkey)
    await hub.start()
    try:
        entry = await _z2m_entry(hass, hub)
        events = async_capture_events(hass, EVENT_HUB)
        issues = ir.async_get(hass)

        def issue(kind: str, device: str | None = None) -> ir.IssueEntry | None:
            ident = f"{kind}_{entry.entry_id}"
            if device:
                ident += "_" + device.replace(":", "_")
            return issues.async_get_issue(DOMAIN, ident)

        # Nothing listens on port 1.
        await entry.runtime_data.async_request(
            "catalog/config", base_url="http://127.0.0.1:1/latest", auto_fetch=False
        )
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(DOMAIN, "update_catalog", {}, blocking=True)
        assert issue("catalog_failed") is not None

        await entry.runtime_data.async_request("catalog/config", base_url=release.base_url)
        await hass.services.async_call(DOMAIN, "update_catalog", {}, blocking=True)
        await hass.async_block_till_done()
        assert issue("catalog_failed") is None
        # The example definitions have the plug only: one issue lists the
        # others. From hub API 1.13 only those generic support does not
        # cover: the simulated devices' clusters are all standard.
        generic = issue("no_definition")
        records = entry.runtime_data.devices
        if any("support" in records[d] for d in (Z2M_SENSOR, Z2M_LIGHT, Z2M_REMOTE)):
            assert {records[d]["support"] for d in (Z2M_SENSOR, Z2M_LIGHT, Z2M_REMOTE)} == {
                "generic_complete"
            }
            assert generic is None
        else:
            assert generic is not None
            assert generic.translation_placeholders["count"] == "3"
            listed = generic.translation_placeholders["devices"]
            for name in ("lumi.weather", "TRADFRI bulb E27 WS opal 980lm", "Remote Control N2"):
                assert f"- {name} (" in listed, listed
            assert "SP 120" not in listed
        missing = {e.data["device"] for e in events if e.data["type"] == "definition_missing"}
        assert missing == {Z2M_SENSOR, Z2M_LIGHT, Z2M_REMOTE}

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert issue("no_definition") is None
    finally:
        await hub.stop()
        await release.stop()


async def test_hubctl_import_from_zha(hass: HomeAssistant, hubctl: Hubctl, tmp_path: Path) -> None:
    """ZHA's zigbee.db (generated) previewed and imported on the real hub."""
    from .test_migration import COORD, ZIGPY_BACKUP, make_db

    path = tmp_path / "zigbee.db"
    make_db(path, 17)
    # The backup of a network whose coordinator is this radio (no IEEE write).
    backup = json.loads(
        json.dumps(ZIGPY_BACKUP).replace(
            COORD, ":".join(SIM_COORDINATOR_IEEE[i : i + 2] for i in range(0, 16, 2))
        )
    )
    (tmp_path / "backup.json").write_text(json.dumps(backup))
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: "127.0.0.1", CONF_PORT: hubctl.port, CONF_TOKEN: "e2e"},
    )
    entry: MockConfigEntry = result["result"]
    await hass.async_block_till_done()
    data = {"database": str(path), "backup": str(tmp_path / "backup.json")}
    preview = await hass.services.async_call(
        DOMAIN, "import_from_zha", data, blocking=True, return_response=True
    )
    assert preview["result"]["network"]["ext_pan_id"] == "a1b2c3d4e5f60718"
    assert preview["result"]["network"]["coordinator"] == "same"
    assert preview["result"]["summary"]["new"] == 2, preview
    rows = {r["ieee"]: r for r in preview["rows"]}
    assert rows["0017880100f1e2d3"]["status"] == "new"
    assert rows["00000000017880ff"]["reason"] == "green_power"
    # The simulated EmberZNet radio has no room for a link key: hubs since 0.7.8 ask.
    applied = await hass.services.async_call(
        DOMAIN,
        "import_from_zha",
        {**data, "apply": True, "force": True, "confirm": True, "confirm_fewer_keys": True},
        blocking=True,
        return_response=True,
    )
    res = applied["result"]
    assert res["network"]["action"] == "restored", res
    assert res["devices"]["new"] == 2 and not res["coordinator_changed"]
    reg = dr.async_get(hass)
    await _wait(hass, lambda: find_device(reg, (DOMAIN, "zb:0017880100f1e2d3"), entry.entry_id))
    light = find_device(reg, (DOMAIN, "zb:0017880100f1e2d3"), entry.entry_id)
    assert light.model == "LCT015"
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_hubctl_alarm_panel(hass: HomeAssistant, hubctl: Hubctl) -> None:
    """The hub's alarm panel (API 1.16): set up in the options, armed and disarmed with its code."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: "127.0.0.1", CONF_PORT: hubctl.port, CONF_TOKEN: "e2e"},
    )
    entry: MockConfigEntry = result["result"]
    await hass.async_block_till_done()
    hub = entry.runtime_data
    reg = er.async_get(hass)

    def panel() -> str | None:
        return reg.async_get_entity_id(
            "alarm_control_panel", DOMAIN, f"{entry.entry_id}_alarm_panel"
        )

    # Off by default; older hubs have none.
    assert panel() is None
    menu = await hass.config_entries.options.async_init(entry.entry_id)
    if not api_has(hub.info.get("api_version"), API_ALARM):
        assert "alarm_panel" not in menu["menu_options"]
        assert not hub.alarm.supported
        await hass.config_entries.async_unload(entry.entry_id)
        return
    assert "alarm_panel" in menu["menu_options"]
    form = {
        "enabled": True,
        "clear_code": False,
        "arm_requires_code": False,
        "exit_delay_s": 0,
        "entry_delay_s": 0,
    }
    result = await hass.config_entries.options.async_configure(
        menu["flow_id"], {"next_step_id": "alarm_panel"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**form, "code": "e2e-1234"}
    )
    assert result["type"] == "create_entry", result
    await _wait(hass, lambda: panel() is not None and hass.states.get(panel()) is not None)
    entity_id = panel()
    assert hass.states.get(entity_id).state == "disarmed"

    async def call(service: str, **data: str) -> None:
        await hass.services.async_call(
            "alarm_control_panel", service, {"entity_id": entity_id, **data}, blocking=True
        )

    await call("alarm_arm_away")
    await _wait(hass, lambda: hass.states.get(entity_id).state == "armed_away")
    with pytest.raises(ServiceValidationError):
        await call("alarm_disarm")
    with pytest.raises(ServiceValidationError):
        await call("alarm_disarm", code="wrong")
    assert hass.states.get(entity_id).state == "armed_away"
    await call("alarm_disarm", code="e2e-1234")
    await _wait(hass, lambda: hass.states.get(entity_id).state == "disarmed")
    await call("alarm_trigger")
    await _wait(hass, lambda: hass.states.get(entity_id).state == "triggered")
    # Not ready: arming out of the alarm is refused (as a keypad's Arm).
    with pytest.raises(ServiceValidationError):
        await call("alarm_arm_away")
    assert hass.states.get(entity_id).state == "triggered"
    await call("alarm_disarm", code="e2e-1234")
    await _wait(hass, lambda: hass.states.get(entity_id).state == "disarmed")

    # The code removed: the hub disables the panel, the entity goes.
    menu = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        menu["flow_id"], {"next_step_id": "alarm_panel"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**form, "clear_code": True}
    )
    assert result["type"] == "create_entry", result
    await _wait(hass, lambda: panel() is None)
    assert not hub.alarm.enabled
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
