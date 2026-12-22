"""Compatibility with zigbee-rs-hub's API: its schema and recorded sessions.

The fixtures (tests/fixtures/hub_api/<release|main>/, written by
tools/update_hub_fixtures.py) are the hub's WebSocket API schema and a client
session its tests recorded, for the hub release the integration supports
and for the hub's main branch. The integration runs against each session
replayed (tests/hub_replay.py); every frame it sends must validate against
that hub's schema, every request it makes while connecting must be one the
session recorded, and the session itself must validate (checked here with
the reference JSON Schema implementation; the hub checks it with its own).
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
import contextlib
import json
from pathlib import Path

import aiohttp
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.zigbee_rs_hub.api import HubApiError, HubClient, api_supported
from custom_components.zigbee_rs_hub.const import CONF_PATH, DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .fake_hub import SENSOR_DEV, TOKEN, FakeHub
from .hub_replay import FIXTURES, ReplayHub, Schema, fixture_sets, load_session

SETS = fixture_sets()
# Requests the integration makes while connecting that the hub's recorded
# session leaves out: the replay answers them `unsupported`, as a hub build
# without the feature does (`alarm/get`, API 1.16: zrh-gw03), and the
# integration must leave the feature out without an error.
UNRECORDED_OPTIONAL = frozenset({"alarm/get"})


def test_both_fixture_sets_are_there() -> None:
    assert SETS == ["main", "release"]
    for name in SETS:
        source = json.loads((FIXTURES / name / "SOURCE.json").read_text())
        assert len(source["sha"]) == 40, source


@pytest.mark.parametrize("name", SETS)
def test_the_integration_speaks_the_hubs_api(name: str) -> None:
    version = Schema(FIXTURES / name / "zrh-api-1.schema.json").version
    assert api_supported(version), version


@pytest.mark.parametrize("name", SETS)
def test_recorded_session_follows_the_schema(name: str) -> None:
    root = FIXTURES / name
    schema = Schema(root / "zrh-api-1.schema.json")
    hello, exchanges = load_session(root / "session.jsonl")
    problems = [f"hello {f.get('type')}: {e}" for f in hello for e in schema.server_errors(f)]
    for ex in exchanges:
        ty = ex.request["type"]
        errs = schema.client_errors(ex.request)
        if ex.invalid:
            assert errs, f"{ty} {ex.request} is recorded as invalid, the schema takes it"
        else:
            problems += [f"{ty}: {e}" for e in errs]
        for reply in ex.replies:
            problems += [f"{ty} → {reply.get('type')}: {e}" for e in schema.server_errors(reply)]
            if (
                reply.get("type") == "result"
                and reply.get("success")
                and ty in schema.defs["results"]
            ):
                problems += [
                    f"{ty} result: {e}" for e in schema.errors(reply.get("result"), "results", ty)
                ]
    assert problems == []


@pytest.fixture(params=SETS)
async def replay(request: pytest.FixtureRequest) -> AsyncGenerator[ReplayHub]:
    """A replayed hub, release and main."""
    hub = ReplayHub(request.param)
    await hub.start()
    yield hub
    await hub.stop()


def recorded_result(name: str, req_type: str) -> dict:
    """The result of the session's first successful `req_type`."""
    _, exchanges = load_session(FIXTURES / name / "session.jsonl")
    for ex in exchanges:
        if ex.request["type"] == req_type:
            for f in ex.replies:
                if f.get("type") == "result" and f.get("success"):
                    return f["result"]
    raise AssertionError(f"no {req_type} in the session")


async def test_integration_against_the_recorded_session(
    hass: HomeAssistant, replay: ReplayHub
) -> None:
    light = recorded_result(replay.name, "devices/get")
    info = recorded_result(replay.name, "hub/info")
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="zigbee-rs hub (replay)",
        unique_id=info["coordinator_ieee"],
        data={
            CONF_HOST: "127.0.0.1",
            CONF_PORT: replay.port,
            CONF_TOKEN: "token",
            CONF_PATH: "/api",
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    # Connecting asked only for what the session recorded (and optional features).
    unrecorded = [r for r in replay.unrecorded if json.loads(r)["type"] not in UNRECORDED_OPTIONAL]
    assert unrecorded == [], replay.unrecorded
    # The recorded device and its light, in its recorded state.
    entities = er.async_get(hass)
    lights = [
        e
        for e in er.async_entries_for_config_entry(entities, entry.entry_id)
        if e.domain == "light"
    ]
    assert len(lights) == 1, lights
    assert not hass.states.async_entity_ids("alarm_control_panel")
    device = dr.async_get(hass).async_get(lights[0].device_id)
    assert device is not None
    assert (DOMAIN, light["id"]) in device.identifiers
    assert (device.manufacturer, device.model) == (light["manufacturer"], light["model"])
    light_entity = lights[0].entity_id
    assert hass.states.get(light_entity).state == "off"

    # A command: the recorded `entities/command` and its state event.
    await hass.services.async_call("light", "turn_on", {"entity_id": light_entity}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(light_entity).state == "on"
    commands = [f for f in replay.sent if f.get("type") == "entities/command"]
    assert [c["command"] for c in commands] == ["turn_on"]

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    # Every frame the integration sent follows the hub's schema.
    assert replay.problems == []


async def test_the_fake_hub_refuses_requests_off_the_schema(fake_hub: FakeHub) -> None:
    """Every test's fake hub checks the integration's requests against the schema."""
    async with aiohttp.ClientSession() as session:
        client = HubClient(session, f"ws://127.0.0.1:{fake_hub.port}/api", TOKEN)
        await client.connect()
        await client.request("hub/info")
        with contextlib.suppress(HubApiError):
            await client.request("devices/get", device=SENSOR_DEV, verbose=True)
        with contextlib.suppress(HubApiError):
            await client.request("network/permit_join", duration_s=300)
        await client.close()
    problems = list(fake_hub.schema_problems)
    fake_hub.schema_problems.clear()
    assert any("devices/get" in p and "verbose" in p for p in problems), problems
    assert any("network/permit_join" in p and "300" in p for p in problems), problems
    assert not any("hub/info" in p for p in problems), problems


@pytest.mark.parametrize("name", SETS)
def test_support_gaps_have_words(name: str) -> None:
    """Every kind of `support_gaps` a hub's schema has (API 1.13) has its words."""
    gap = Schema(FIXTURES / name / "zrh-api-1.schema.json").defs.get("support_gap")
    if gap is None:
        pytest.skip("the hub's API has no support coverage (before 1.13)")
    strings = json.loads(
        (Path(__file__).parent.parent / "custom_components" / DOMAIN / "strings.json").read_text()
    )
    words = strings["selector"]["support_gap"]["options"]
    assert sorted(set(gap["properties"]["kind"]["enum"]) - set(words)) == []
