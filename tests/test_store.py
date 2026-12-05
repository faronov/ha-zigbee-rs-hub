"""The hub's storage (API 1.10): repair issues from `hub/system` `store` and the
`store` event, permit join refused while the store is unavailable, diagnostics."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from datetime import timedelta
from typing import Any

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.zigbee_rs_hub.const import DOMAIN, REPAIR_CHECK_INTERVAL
from custom_components.zigbee_rs_hub.diagnostics import async_get_config_entry_diagnostics
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from .fake_hub import FakeHub
from .test_init import wait_for
from .test_network import hub_eid

ERROR = "no hubdata partition"


def store(state: str, fill_pct: int, **extra: Any) -> dict[str, Any]:
    """`hub/system` `store` of a 128 KiB journal."""
    return {
        "volatile": False,
        "journal_sectors": 32,
        "journal_live_sectors": 30,
        "journal_generation": 4,
        "journal_extended": False,
        "used_bytes": 1024 * fill_pct,
        "capacity_bytes": 100 * 1024,
        "fill_pct": fill_pct,
        "refused": 0,
        "state": state,
        **extra,
    }


class StoreHub(FakeHub):
    """The fake hub with `hub/system` `store` and the permit-join refusal."""

    def __init__(self) -> None:
        super().__init__()
        self.api_version = "1.10"
        self.store = store("ok", 40)
        self.boot_id = "33977575"
        # Set: the next `hub/system` is answered with the store as it is
        # now, once the event is set (an answer that crosses a `store` event).
        self.hold: asyncio.Event | None = None
        self.held = asyncio.Event()

    async def _answer(self, ws, subs, req: dict[str, Any]) -> None:
        async def send(success: bool, body: dict[str, Any]) -> None:
            await ws.send_json({"type": "result", "id": req["id"], "success": success, **body})

        kind = req.get("type")
        if kind == "hub/system":
            answer = {
                "version": "tbr-hub 0.5.0",
                "boot_id": self.boot_id,
                "store": dict(self.store),
            }
            if self.hold is not None:
                hold, self.hold = self.hold, None
                self.held.set()
                await hold.wait()
            await send(True, {"result": answer})
        elif (
            kind == "network/permit_join"
            and req.get("duration_s")
            and self.store["state"] == "unavailable"
            and req.get("confirm_unsaved") is not True
        ):
            message = (
                f"the host store could not be opened ({self.store['error']}): a device paired"
                ' now is lost at the next restart. Send again with "confirm_unsaved": true'
                " to open joining anyway"
            )
            await send(False, {"error": {"code": "store_unavailable", "message": message}})
        else:
            await super()._answer(ws, subs, req)


@pytest.fixture
async def fake_hub() -> AsyncGenerator[StoreHub]:
    hub = StoreHub()
    await hub.start()
    yield hub
    await hub.stop()


def issue(hass: HomeAssistant, entry: MockConfigEntry, kind: str) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{kind}_{entry.entry_id}")


def store_issues(hass: HomeAssistant, entry: MockConfigEntry) -> list[str]:
    kinds = ("store_almost_full", "store_full", "store_unavailable", "store_error")
    return [k for k in kinds if issue(hass, entry, k) is not None]


async def setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def reconnect(hass: HomeAssistant, hub: FakeHub, entry: MockConfigEntry) -> None:
    connections = hub.connections
    await hub.drop()
    await wait_for(hass, lambda: hub.connections > connections)
    await wait_for(hass, lambda: entry.runtime_data.connected)
    await hass.async_block_till_done()


async def test_store_issues_follow_hub_system_and_events(
    hass: HomeAssistant, fake_hub: StoreHub, config_entry: MockConfigEntry
) -> None:
    fake_hub.store = store("almost_full", 83)
    await setup(hass, config_entry)
    await wait_for(hass, lambda: store_issues(hass, config_entry) == ["store_almost_full"])
    almost = issue(hass, config_entry, "store_almost_full")
    assert almost.severity is ir.IssueSeverity.WARNING
    assert not almost.is_fixable
    assert almost.translation_placeholders["fill_pct"] == "83"
    assert almost.translation_placeholders["used"] == "83 KiB"
    assert almost.translation_placeholders["capacity"] == "100 KiB"

    # Ignored; filling up: the `full` issue shows anyway, with the bytes of
    # the `hub/system` read the event sets off.
    ir.async_ignore_issue(hass, DOMAIN, f"store_almost_full_{config_entry.entry_id}", True)
    fake_hub.store = store("full", 99, refused=3)
    await fake_hub.push("network", {"topic": "store", "state": "full", "fill_pct": 99})
    await wait_for(hass, lambda: store_issues(hass, config_entry) == ["store_full"])
    full = issue(hass, config_entry, "store_full")
    assert full.severity is ir.IssueSeverity.ERROR
    assert full.dismissed_version is None
    await wait_for(
        hass,
        lambda: issue(hass, config_entry, "store_full").translation_placeholders["refused"] == "3",
    )
    assert config_entry.runtime_data.monitor.store["refused"] == 3

    # Back below 80 % (`hub/system` says `ok` from there): the event's
    # `almost_full` stands until the hub says `ok` (below 75 %).
    fake_hub.store = store("ok", 78)
    await fake_hub.push("network", {"topic": "store", "state": "almost_full", "fill_pct": 78})
    await wait_for(
        hass,
        lambda: (
            (almost := issue(hass, config_entry, "store_almost_full")) is not None
            and almost.translation_placeholders["used"] == "78 KiB"
        ),
    )
    assert store_issues(hass, config_entry) == ["store_almost_full"]
    assert config_entry.runtime_data.monitor.store["state"] == "almost_full"
    fake_hub.store = store("ok", 70)
    await fake_hub.push("network", {"topic": "store", "state": "ok", "fill_pct": 70})
    await wait_for(hass, lambda: store_issues(hass, config_entry) == [])

    # At the next connection `hub/system` says how it is.
    fake_hub.store = store("full", 97, refused=1)
    await reconnect(hass, fake_hub, config_entry)
    await wait_for(hass, lambda: store_issues(hass, config_entry) == ["store_full"])

    # The issues go with the entry's unload (found again at the next set-up).
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert store_issues(hass, config_entry) == []


async def periodic(hass: HomeAssistant, n: int) -> None:
    """The `n`-th periodic repair check since the set-up."""
    async_fire_time_changed(
        hass, dt_util.utcnow() + n * REPAIR_CHECK_INTERVAL + timedelta(seconds=1)
    )
    await hass.async_block_till_done()


async def test_store_state_without_an_event_is_read_periodically(
    hass: HomeAssistant, fake_hub: StoreHub, config_entry: MockConfigEntry
) -> None:
    fake_hub.store = store("ok", 70)
    await setup(hass, config_entry)
    await wait_for(hass, lambda: config_entry.runtime_data.monitor.store is not None)

    # Away while the fill passed 80 % and came back to 77 %: the hub keeps
    # `almost_full` (no event at the reconnect), `hub/system` says `ok`.
    fake_hub.store = store("ok", 77)
    await reconnect(hass, fake_hub, config_entry)
    await wait_for(hass, lambda: config_entry.runtime_data.monitor.store["fill_pct"] == 77)
    assert store_issues(hass, config_entry) == []

    # 85 % with no event (the hub's state did not change): the periodic
    # check reads it.
    fake_hub.store = store("almost_full", 85)
    calls = len(fake_hub.calls("hub/system"))
    await periodic(hass, 1)
    await wait_for(hass, lambda: store_issues(hass, config_entry) == ["store_almost_full"])
    assert len(fake_hub.calls("hub/system")) == calls + 1

    # A reconnect at 77 % keeps it (the hub's hysteresis: `ok` below 75 %).
    fake_hub.store = store("ok", 77)
    await reconnect(hass, fake_hub, config_entry)
    await wait_for(hass, lambda: config_entry.runtime_data.monitor.store["fill_pct"] == 77)
    assert store_issues(hass, config_entry) == ["store_almost_full"]
    fake_hub.store = store("ok", 74)
    await periodic(hass, 2)
    await wait_for(hass, lambda: store_issues(hass, config_entry) == [])

    # After the hub restarted (another `boot_id`) it starts without one.
    fake_hub.store = store("almost_full", 82)
    await periodic(hass, 3)
    await wait_for(hass, lambda: store_issues(hass, config_entry) == ["store_almost_full"])
    fake_hub.store, fake_hub.boot_id = store("ok", 77), "0badf00d"
    await reconnect(hass, fake_hub, config_entry)
    await wait_for(hass, lambda: store_issues(hass, config_entry) == [])
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_a_hub_with_api_1_11_reports_the_announced_state_itself(
    hass: HomeAssistant, fake_hub: StoreHub, config_entry: MockConfigEntry
) -> None:
    fake_hub.api_version = "1.11"
    fake_hub.store = store("almost_full", 85)
    await setup(hass, config_entry)
    await wait_for(hass, lambda: store_issues(hass, config_entry) == ["store_almost_full"])

    # Away while the fill went below 75 % and back up to 77 %: the hub says
    # `ok` (its hysteresis ended), not overridden by the state before.
    fake_hub.store = store("ok", 77)
    await reconnect(hass, fake_hub, config_entry)
    await wait_for(hass, lambda: store_issues(hass, config_entry) == [])
    assert config_entry.runtime_data.monitor.store["state"] == "ok"
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_an_older_hub_system_answer_does_not_undo_a_store_event(
    hass: HomeAssistant, fake_hub: StoreHub, config_entry: MockConfigEntry
) -> None:
    fake_hub.store = store("full", 99, refused=2)
    await setup(hass, config_entry)
    await wait_for(hass, lambda: store_issues(hass, config_entry) == ["store_full"])

    # The connection's `hub/system` answer says `full`; a `full` →
    # `almost_full` event comes before it.
    fake_hub.hold = asyncio.Event()
    fake_hub.held.clear()
    hold = fake_hub.hold
    await reconnect(hass, fake_hub, config_entry)
    await wait_for(hass, fake_hub.held.is_set)
    updates = async_capture_events(hass, ir.EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED)
    fake_hub.store = store("almost_full", 85)
    await fake_hub.push("network", {"topic": "store", "state": "almost_full", "fill_pct": 85})
    await wait_for(hass, lambda: store_issues(hass, config_entry) == ["store_almost_full"])
    hold.set()
    # The event's own `hub/system` read (after the held one) gives its bytes.
    await wait_for(
        hass,
        lambda: (
            issue(hass, config_entry, "store_almost_full").translation_placeholders["used"]
            == "85 KiB"
        ),
    )
    assert store_issues(hass, config_entry) == ["store_almost_full"]
    full = f"store_full_{config_entry.entry_id}"
    assert [e.data["action"] for e in updates if e.data["issue_id"] == full] == ["remove"]
    assert await hass.config_entries.async_unload(config_entry.entry_id)


CAUSE = "a value could not be read"
STUCK = f"compaction stuck at a flash error: {CAUSE}"


def stuck(fill_pct: int, **extra: Any) -> dict[str, Any]:
    """`hub/system` `store` while its compactions are stuck (API 1.11)."""
    return store("error", fill_pct, error=STUCK, compaction_error=CAUSE, **extra)


async def test_stuck_compactions_raise_store_error(
    hass: HomeAssistant, fake_hub: StoreHub, config_entry: MockConfigEntry
) -> None:
    fake_hub.api_version = "1.11"
    fake_hub.store = store("ok", 60)
    await setup(hass, config_entry)
    await wait_for(hass, lambda: config_entry.runtime_data.monitor.store is not None)

    # The event carries `error`; the `hub/system` read it sets off gives
    # the bare cause (`compaction_error`) and the bytes.
    fake_hub.store = stuck(88, refused=2)
    await fake_hub.push(
        "network", {"topic": "store", "state": "error", "fill_pct": 88, "error": STUCK}
    )
    await wait_for(hass, lambda: store_issues(hass, config_entry) == ["store_error"])
    assert issue(hass, config_entry, "store_error").severity is ir.IssueSeverity.ERROR
    await wait_for(
        hass,
        lambda: (
            (placeholders := issue(hass, config_entry, "store_error").translation_placeholders)[
                "error"
            ]
            == CAUSE
            and placeholders["refused"] == "2"
        ),
    )

    # A compaction succeeded: back to the fill's state.
    fake_hub.store = store("almost_full", 82)
    await fake_hub.push("network", {"topic": "store", "state": "almost_full", "fill_pct": 82})
    await wait_for(hass, lambda: store_issues(hass, config_entry) == ["store_almost_full"])
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_an_answer_crossing_an_error_event_keeps_its_error(
    hass: HomeAssistant, fake_hub: StoreHub, config_entry: MockConfigEntry
) -> None:
    fake_hub.api_version = "1.11"
    fake_hub.store = store("ok", 60)
    await setup(hass, config_entry)
    monitor = config_entry.runtime_data.monitor
    await wait_for(hass, lambda: monitor.store is not None)

    # The connection's `hub/system` answer says `ok`; an `error` event
    # comes before it.
    fake_hub.hold = asyncio.Event()
    fake_hub.held.clear()
    hold = fake_hub.hold
    await reconnect(hass, fake_hub, config_entry)
    await wait_for(hass, fake_hub.held.is_set)
    seen: list[dict[str, Any] | None] = []
    check = monitor._check_store

    def record(state: Any) -> None:
        seen.append(dict(state) if isinstance(state, dict) else None)
        check(state)

    monitor._check_store = record
    fake_hub.store = stuck(88)
    await fake_hub.push(
        "network", {"topic": "store", "state": "error", "fill_pct": 88, "error": STUCK}
    )
    await wait_for(hass, lambda: store_issues(hass, config_entry) == ["store_error"])
    hold.set()
    # The event, the held answer and a read after it.
    await wait_for(hass, lambda: len(seen) >= 3)
    assert all(s is not None and s["state"] == "error" and s.get("error") for s in seen), seen
    assert store_issues(hass, config_entry) == ["store_error"]
    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def test_store_unavailable_refuses_permit_join(
    hass: HomeAssistant, fake_hub: StoreHub, config_entry: MockConfigEntry
) -> None:
    fake_hub.store = store("unavailable", 0, error=ERROR)
    await setup(hass, config_entry)
    await wait_for(hass, lambda: store_issues(hass, config_entry) == ["store_unavailable"])
    unavailable = issue(hass, config_entry, "store_unavailable")
    assert unavailable.severity is ir.IssueSeverity.ERROR
    assert unavailable.translation_placeholders["error"] == ERROR

    diag = await async_get_config_entry_diagnostics(hass, config_entry)
    assert diag["store"]["state"] == "unavailable"
    assert diag["store"]["error"] == ERROR

    # The button and the service: a translated error naming the reason.
    button = hub_eid(hass, config_entry, "button", "permit_join")
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
    assert err.value.translation_key == "store_unavailable"
    assert err.value.translation_placeholders["error"] == ERROR
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(DOMAIN, "permit_join", {"duration": 60}, blocking=True)
    assert err.value.translation_key == "store_unavailable"
    assert "confirm_unsaved" not in fake_hub.calls("network/permit_join")[-1]

    # Closing always goes; `confirm_unsaved` opens it anyway.
    await hass.services.async_call(DOMAIN, "permit_join", {"duration": 0}, blocking=True)
    await hass.services.async_call(
        DOMAIN, "permit_join", {"duration": 60, "confirm_unsaved": True}, blocking=True
    )
    assert fake_hub.calls("network/permit_join")[-1]["confirm_unsaved"] is True
    assert fake_hub.network["permit_join_s"] == 60

    # The hub booted with its storage again.
    fake_hub.store = store("ok", 40)
    await reconnect(hass, fake_hub, config_entry)
    await wait_for(hass, lambda: store_issues(hass, config_entry) == [])
    await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
    assert "error" not in (await async_get_config_entry_diagnostics(hass, config_entry))["store"]
    assert await hass.config_entries.async_unload(config_entry.entry_id)
