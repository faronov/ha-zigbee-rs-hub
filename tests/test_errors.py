"""A hub error's `reason` and `hint` (hub API 1.15) reach the user."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.zigbee_rs_hub.api import HubApiError
from custom_components.zigbee_rs_hub.const import DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .fake_hub import FakeHub
from .test_network import hub_eid

HINT = "create one: Create network on the Network card, or New network in the settings"


class NoNetworkHub(FakeHub):
    """A hub without a Zigbee network: opening joining is refused."""

    async def _answer(self, ws, subs, req: dict[str, Any]) -> None:
        if req.get("type") == "network/permit_join" and req.get("duration_s"):
            error = {
                "code": "network_not_up",
                "message": "there is no Zigbee network yet",
                "reason": "no_network",
                "hint": HINT,
            }
            await ws.send_json(
                {"type": "result", "id": req["id"], "success": False, "error": error}
            )
        else:
            await super()._answer(ws, subs, req)


@pytest.fixture
async def fake_hub() -> AsyncGenerator[NoNetworkHub]:
    hub = NoNetworkHub()
    await hub.start()
    yield hub
    await hub.stop()


async def test_permit_join_says_what_to_do(
    hass: HomeAssistant, fake_hub: NoNetworkHub, setup_entry: MockConfigEntry
) -> None:
    button = hub_eid(hass, setup_entry, "button", "permit_join")
    for call in (
        ("button", "press", {"entity_id": button}),
        (DOMAIN, "permit_join", {"duration": 60}),
    ):
        with pytest.raises(HomeAssistantError) as err:
            await hass.services.async_call(*call, blocking=True)
        assert "there is no Zigbee network yet" in str(err.value)
        assert HINT in str(err.value)
        cause = err.value.__cause__
        assert isinstance(cause, HubApiError)
        assert (cause.code, cause.reason, cause.hint) == ("network_not_up", "no_network", HINT)


def test_an_error_without_a_hint_reads_as_before() -> None:
    assert str(HubApiError("busy", "the NCP is busy")) == "busy: the NCP is busy"
    assert str(HubApiError("busy", "")) == "busy"
