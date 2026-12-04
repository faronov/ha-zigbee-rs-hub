"""Hub API version negotiation: supported majors, minors feature by feature."""

from __future__ import annotations

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.zigbee_rs_hub.api import (
    API_NETWORK,
    API_REMOVAL_WAIT,
    API_STORE_ANNOUNCED,
    api_has,
    api_supported,
    parse_api_version,
)
from custom_components.zigbee_rs_hub.const import DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .fake_hub import FakeHub


@pytest.mark.parametrize(
    ("version", "parsed"),
    [("1.11", (1, 11)), ("2.0", (2, 0)), ("1.3.1", (1, 3)), ("1", None), ("x.1", None), ("", None)],
)
def test_parse(version: str, parsed: tuple[int, int] | None) -> None:
    assert parse_api_version(version) == parsed


def test_supported_majors_are_explicit() -> None:
    assert api_supported("1.0")
    assert api_supported("1.11")
    # A hub without `api_version` speaks 1.0.
    assert api_supported(None)
    assert not api_supported("2.0")
    assert not api_supported("0.9")
    assert not api_supported("garbage")


def test_minors_are_numbers_and_a_new_major_is_no_later_minor() -> None:
    assert api_has("1.10", API_REMOVAL_WAIT)
    assert not api_has("1.5", API_REMOVAL_WAIT)
    assert api_has("1.11", API_STORE_ANNOUNCED)
    assert not api_has("1.9", API_STORE_ANNOUNCED)
    assert not api_has("2.0", API_NETWORK)
    assert not api_has("2.12", API_STORE_ANNOUNCED)
    assert not api_has(None, API_NETWORK)
    assert api_has(None, (1, 0))


async def test_setup_waits_for_a_hub_api_it_speaks(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry
) -> None:
    fake_hub.api_version = "2.0"
    config_entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    issue_id = f"unsupported_api_{config_entry.entry_id}"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_placeholders["version"] == "2.0"
    assert issue.translation_placeholders["supported"] == "1.x"
    # Back on a 1.x hub: connected, the issue gone.
    fake_hub.api_version = "1.11"
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
