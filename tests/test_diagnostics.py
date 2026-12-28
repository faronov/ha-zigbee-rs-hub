"""Diagnostics: the hub's state, for the hub's device and the entry, and what they hide."""

from __future__ import annotations

from collections.abc import AsyncGenerator
import json
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.zigbee_rs_hub.const import DOMAIN
from custom_components.zigbee_rs_hub.diagnostics import (
    async_get_config_entry_diagnostics,
    async_get_device_diagnostics,
)
from custom_components.zigbee_rs_hub.hub import find_device
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from .fake_hub import COORDINATOR_IEEE, LIGHT_DEV
from .test_crash import CrashHub, record
from .test_init import wait_for

REDACTED = "**REDACTED**"
SSID, IP, MAC = "Upstairs-5G", "192.168.77.12", "10:51:db:00:11:22"
EPID = "f0e1d2c3b4a59687"

SYSTEM = {
    "version": "zrh-gw90-0.7.8",
    "uptime_s": 4711,
    "reset_reason": 4,
    "heap": {"free": 88_000, "min_free": 41_000},
    # As real hubs answer: the address and the IEEE address are in texts too.
    "wifi": {"ssid": SSID, "ip": IP, "mac": MAC, "rssi": -61, "state": f"up, ws://{IP}/api"},
    "ethernet": {"ip": None, "state": "off (setting)"},
    "host": {"hostname": "attic-pi", "kernel": "6.8.0-142-generic", "os": "linux"},
    "data_dir": "/home/anna/zigbee",
    "radio": {"url": "tcp://slzb-06.lan:6638", "last_error": "connect slzb-06.lan:6638: timed out"},
    "store": {"state": "ok", "fill_pct": 5},
    "crash": {"crashed": True, "reset": "panic", "records": 1, "unacked": 1},
    "ncp_update": {
        "backend": {
            "found": f"EmberZNet NCP, EZSP 18, stack 10.1.0.0, EUI-64 {COORDINATOR_IEEE.upper()}"
        },
        "backup_epid": EPID,
        "message": f"network {EPID} restored onto the new NCP",
    },
    "ncp": {"fw": "EmberZNet 10.1.0.0 build 0", "restarts": 2},
}
COUNTERS = {
    "counters": [{"group": "mac", "id": "0x0005", "name": "mac_tx_unicast_failed", "value": 5}]
}


class StatusHub(CrashHub):
    """A hub with `hub/system`, crash records and the radio's counters."""

    def __init__(self) -> None:
        super().__init__()
        self.answers = True
        self.system_answer = SYSTEM
        self.records = [record(1, log=[f"INFO wifi: {SSID}"])]
        self.maint.maintenance = ["diagnostics"]

    async def _answer(self, ws, subs, req: dict[str, Any]) -> None:
        kind = req.get("type")
        if kind not in ("hub/system", "network/diagnostics"):
            await super()._answer(ws, subs, req)
        elif self.answers:
            result = self.system_answer if kind == "hub/system" else COUNTERS
            await ws.send_json(
                {"type": "result", "id": req["id"], "success": True, "result": result}
            )


@pytest.fixture
async def fake_hub() -> AsyncGenerator[StatusHub]:
    hub = StatusHub()
    await hub.start()
    yield hub
    await hub.stop()


async def hub_diagnostics(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    """The download of the hub's device."""
    ident = (DOMAIN, f"hub_{entry.entry_id}")
    dev = find_device(dr.async_get(hass), ident, entry.entry_id)
    return (await async_get_device_diagnostics(hass, entry, dev))["hub"]


async def both(hass: HomeAssistant, entry: MockConfigEntry) -> list[dict[str, Any]]:
    """The hub device's and the entry's."""
    return [
        await hub_diagnostics(hass, entry),
        await async_get_config_entry_diagnostics(hass, entry),
    ]


async def test_the_hubs_state(
    hass: HomeAssistant, fake_hub: StatusHub, setup_entry: MockConfigEntry
) -> None:
    await wait_for(hass, lambda: setup_entry.runtime_data.crashes.supported)
    for diag in await both(hass, setup_entry):
        assert diag["connected"] is True
        assert diag["system"]["uptime_s"] == 4711
        assert diag["system"]["heap"] == {"free": 88_000, "min_free": 41_000}
        assert diag["system"]["reset_reason"] == 4
        assert diag["system"]["ethernet"] == {"ip": None, "state": "off (setting)"}
        assert "system_last_known" not in diag
        assert "system_error" not in diag
        assert diag["store"]["state"] == "ok"
        assert [r["id"] for r in diag["crashes"]["records"]] == [1]
        assert "log" not in diag["crashes"]["records"][0]
        assert diag["network"]["state"] == "up"
        assert diag["network"]["channel"] == 17
        assert diag["radio"] == COUNTERS


async def test_nothing_names_the_hub_or_the_home(
    hass: HomeAssistant, fake_hub: StatusHub, setup_entry: MockConfigEntry
) -> None:
    fake_hub.network["ncp"] = {"fw": "0.1.15", "ieee": COORDINATOR_IEEE}
    for diag in await both(hass, setup_entry):
        text = json.dumps(diag).lower()
        for secret in (
            SSID,
            IP,
            MAC,
            EPID,
            COORDINATOR_IEEE,
            "attic-pi",
            "anna",
            "slzb-06.lan",
            "127.0.0.1",
            "secret-token",
        ):
            assert secret.lower() not in text, secret
        system = diag["system"]
        assert system["wifi"] == {
            "ssid": REDACTED,
            "ip": REDACTED,
            "mac": REDACTED,
            "rssi": -61,
            "state": f"up, ws://{REDACTED}/api",
        }
        # Versions look like addresses and stay; so does the rest of `host`.
        assert system["ncp"]["fw"] == "EmberZNet 10.1.0.0 build 0"
        assert system["ncp_update"]["backend"]["found"] == (
            f"EmberZNet NCP, EZSP 18, stack 10.1.0.0, EUI-64 {REDACTED}"
        )
        assert system["host"]["kernel"] == "6.8.0-142-generic"
        assert system["radio"]["last_error"] == f"connect {REDACTED}:6638: timed out"
    # The devices keep their addresses: without them nobody could tell them apart.
    assert LIGHT_DEV in {d["id"] for d in diag["devices"]}


async def test_a_hub_that_does_not_answer(
    hass: HomeAssistant, fake_hub: StatusHub, setup_entry: MockConfigEntry
) -> None:
    await wait_for(hass, lambda: setup_entry.runtime_data.monitor.system is not None)
    fake_hub.answers = False
    with patch("custom_components.zigbee_rs_hub.diagnostics.TIMEOUT", 0.05):
        for diag in await both(hass, setup_entry):
            assert "system" not in diag
            assert "no answer" in diag["system_error"]
            assert diag["system_last_known"]["uptime_s"] == 4711
            assert "no answer" in diag["radio_error"]
    # Away altogether.
    await fake_hub.stop()
    await wait_for(hass, lambda: not setup_entry.runtime_data.connected)
    for diag in await both(hass, setup_entry):
        assert diag["connected"] is False
        assert diag["system_last_known"]["uptime_s"] == 4711
        assert "127.0.0.1" not in json.dumps(diag)
        assert COORDINATOR_IEEE not in json.dumps(diag)


async def test_an_older_hub(
    hass: HomeAssistant, fake_hub: StatusHub, config_entry: MockConfigEntry
) -> None:
    # Neither crash records nor the radio's counters, and a shorter `hub/system`.
    fake_hub.crash_api = False
    fake_hub.maint.maintenance = None
    fake_hub.system_answer = fake_hub.system()
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await wait_for(hass, lambda: config_entry.runtime_data.monitor.system is not None)
    for diag in await both(hass, config_entry):
        assert not {"crashes", "radio", "radio_error", "system_error"} & set(diag)
        assert diag["system"] == {"version": "tbr-hub 0.4.4", "uptime_s": 30, "reset_reason": 1}
    assert not fake_hub.calls("network/diagnostics")
    await hass.config_entries.async_unload(config_entry.entry_id)
