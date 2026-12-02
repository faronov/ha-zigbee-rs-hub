"""The add_install_code service (hub API 1.10, docs/install-codes.md of the hub)."""

from __future__ import annotations

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.zigbee_rs_hub.const import DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from .fake_hub import FakeHub

QR = "Z:0017880108A1B2C3$I:83FED3407A939723A5C639B26916D505C3B5%G$M:1"


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _add(hass: HomeAssistant, data: dict) -> dict:
    return await hass.services.async_call(
        DOMAIN, "add_install_code", data, blocking=True, return_response=True
    )


async def test_add_install_code_then_permit_join(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry
) -> None:
    fake_hub.maint.maintenance = ["diagnostics", "install_codes", "install_code_only"]
    await _setup(hass, config_entry)
    r = await _add(hass, {"code": QR, "duration": 120, "install_code_only": True, "ttl": 600})
    assert r == {
        "device": "zb:0017880108a1b2c3",
        "expires_in_s": 600,
        "format": "csa_qr",
        "code_bytes": 16,
        "permit_join_s": 120,
    }
    add = fake_hub.calls("network/install_code/add")[-1]
    assert (add["code"], add["ttl_s"], "ieee" in add) == (QR, 600, False)
    pj = fake_hub.calls("network/permit_join")[-1]
    assert (pj["duration_s"], pj["install_code_only"]) == (120, True)

    # The code alone with the IEEE address; duration 0: no permit join.
    joins = len(fake_hub.calls("network/permit_join"))
    r = await _add(
        hass,
        {
            "code": "83FE D340 7A93 9723 A5C6 39B2 6916 D505 C3B5",
            "ieee": "00:17:88:01:08:a1:b2:c3",
            "duration": 0,
        },
    )
    assert r["format"] == "hex"
    assert fake_hub.calls("network/install_code/add")[-1]["ieee"] == "00:17:88:01:08:a1:b2:c3"
    assert len(fake_hub.calls("network/permit_join")) == joins
    # Joining for everyone: the request is as before (no install_code_only).
    await _add(hass, {"code": QR})
    assert "install_code_only" not in fake_hub.calls("network/permit_join")[-1]

    # The hub's refusal of the code is the user's to fix.
    with pytest.raises(ServiceValidationError) as e:
        await _add(hass, {"code": "Z:0017880108A1B2C3$I:83FED3407A939723A5C639B26916D505C3B4"})
    assert e.value.translation_key == "install_code_invalid"
    assert "CRC" in e.value.translation_placeholders["message"]
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_install_codes_need_a_coordinator_that_takes_them(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry
) -> None:
    # The zigbee-rs NCP (ZRHP): no `install_codes` in maintenance.
    fake_hub.maint.maintenance = ["diagnostics"]
    await _setup(hass, config_entry)
    with pytest.raises(ServiceValidationError) as e:
        await _add(hass, {"code": QR})
    assert e.value.translation_key == "install_codes_unsupported"
    assert not fake_hub.calls("network/install_code/add")
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_install_code_only_needs_its_policy(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry
) -> None:
    fake_hub.maint.maintenance = ["diagnostics", "install_codes"]
    await _setup(hass, config_entry)
    with pytest.raises(ServiceValidationError) as e:
        await _add(hass, {"code": QR, "install_code_only": True})
    assert e.value.translation_key == "install_code_only_unsupported"
    assert not fake_hub.calls("network/install_code/add")
    await hass.config_entries.async_unload(config_entry.entry_id)
