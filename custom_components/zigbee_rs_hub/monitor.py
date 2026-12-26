"""Hub events on Home Assistant's bus, and the hub's repair issues.

The hub has no join, leave or announce events of its own (device-support
14.2): life-cycle events are derived from its `devices` topic, the catalog
status and `hub/system`, and fired as `zigbee_rs_hub_event` (logbook.py
describes them):

| `type`                | from                                                      |
|-----------------------|-----------------------------------------------------------|
| `device_joined`       | `device_added` of a device being interviewed              |
| `device_added`        | `device_added` otherwise (Green Power, imported)          |
| `device_left`         | the record's `unavailable_reason: "left"` appears         |
| `device_rejoined`     | it goes again, or the record's NWK address changed        |
| `device_removed`      | `device_removed`                                          |
| `interview_started`   | `interview_progress` of a device not being interviewed    |
| `interview_complete`  | the record's `interview` (after `in_progress`, `partial`) |
| `interview_partial`   | the record's `interview`                                  |
| `definition_resolved` | the record's `definition` layers (not while interviewed)  |
| `definition_removed`  | the same, back to generic only                            |
| `definition_missing`  | catalog/status `missing`: nothing to fetch, or refused    |
| `hub_crashed`         | a new crash record (`hub/crash`, API 1.7), else hub/system `reset_reason` |

A device's leaves and rejoins: at most two a minute; a change past that is
fired when the minute ends, if it still holds (the last event always tells
the device's state), and a rejoin right after one (a new NWK address) is
not repeated. Every `entity_event` of an event entity is fired as
`zigbee_rs_hub_action` (`type` = the event type, `subtype` as in
device_trigger.py).

Repair issues: the hub crashed (API 1.7: one per crash record nobody has
seen, crash.py; older hubs: the last reset was a crash); the devices without a
definition (generic only: one issue listing them; from API 1.13 only those
whose record's `support` is `generic_partial`, each with its `support_gaps`
in words, the selector `support_gap` of strings.json; a device whose catalog
matches need features this firmware lacks: one each); an interview partial
for hours (fix: re-interview); a device offline for a day or gone (left);
the last catalog update failed (fix: retry); a device removal that waits
for a sleeping device or failed (API 1.6, from the device record's
`removal` fields, the `device_removal` event and the answers to Home
Assistant's own `devices/remove`; fix: force the removal, or keep the
device); the hub's storage almost full, full (new devices are not saved)
or not opened (the hub runs from RAM; API 1.10: `hub/system` `store` at
every connection, the `store` event); the radio restarted itself twice within
an hour because its Zigbee stack kept failing (API 1.19: `network/info`
`stack`), for a day after the last restart. They go when the condition does.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from functools import partial
import logging
import time
from typing import TYPE_CHECKING, Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util import dt as dt_util

from . import const, crash
from .api import API_NETWORK_LOG, HubApiError, HubError, api_has
from .const import DOMAIN, EVENT_ACTION, EVENT_HUB
from .owners import find_device

if TYPE_CHECKING:
    from .hub import ZigbeeRsHub

_LOGGER = logging.getLogger(__name__)

# ESP-IDF `esp_reset_reason_t` values of a crash (hub/system `reset_reason`).
CRASH_REASONS = {
    4: "panic",
    5: "interrupt watchdog",
    6: "task watchdog",
    7: "watchdog",
    9: "brownout",
    15: "CPU lock-up",
}
# Leave/rejoin events of a device sent in `const.EVENT_DEDUPE`, at most.
_PRESENCE_BURST = 2
# Devices listed in the issue of the devices without a definition, at most.
_LIST_MAX = 20
# Two boot times this close are the same boot (HA's clock minus `uptime_s`).
_SAME_BOOT = 120.0
# After an interview that left a device generic only: read the catalog's
# `missing` again (the hub announces only devices with shards to fetch).
_CATALOG_RECHECK = 5.0
# A removal Home Assistant did not ask for (the hub's web UI, MQTT) is shown
# while it waits only when it may wait longer than this (s): a sleeping
# device's, not a mains device's (the hub gives it 15 s).
_REMOVAL_LONG_WAIT = 60.0

ISSUE_HUB_CRASH = "hub_crash"
# The hub speaks an API major the integration does not (hub.py).
ISSUE_UNSUPPORTED_API = "unsupported_api"
ISSUE_CATALOG_FAILED = "catalog_failed"
ISSUE_NO_DEFINITION = "no_definition"
ISSUE_DEFINITION_REFUSED = "definition_refused"
ISSUE_INTERVIEW_PARTIAL = "interview_partial"
ISSUE_DEVICE_OFFLINE = "device_offline"
ISSUE_DEVICE_LEFT = "device_left"
ISSUE_REMOVAL_PENDING = "removal_pending"
ISSUE_REMOVAL_FAILED = "removal_failed"
ISSUE_STORE_ALMOST_FULL = "store_almost_full"
ISSUE_STORE_FULL = "store_full"
ISSUE_STORE_UNAVAILABLE = "store_unavailable"
ISSUE_STORE_ERROR = "store_error"
ISSUE_RADIO_STACK = "radio_stack"
# The radio's restarts for a failing stack: this close to each other they are
# an issue, for this long after the last (s).
_RADIO_RESTARTS_WITHIN = 3600
_RADIO_ISSUE_FOR = timedelta(days=1)
_HUB_ISSUES_URL = "https://github.com/faronov/zigbee-rs-hub/issues"
# The host store's `state` (`hub/system` `store`, the `store` event) → its
# issue; `ok` has none. One issue per state: an ignored `almost_full` does
# not hide `full`.
_STORE_ISSUES = {
    "almost_full": (ISSUE_STORE_ALMOST_FULL, ir.IssueSeverity.WARNING),
    "full": (ISSUE_STORE_FULL, ir.IssueSeverity.ERROR),
    "unavailable": (ISSUE_STORE_UNAVAILABLE, ir.IssueSeverity.ERROR),
    # API 1.11: its compactions are stuck at a flash error.
    "error": (ISSUE_STORE_ERROR, ir.IssueSeverity.ERROR),
}
_DEVICE_ISSUES = (
    ISSUE_DEFINITION_REFUSED,
    ISSUE_INTERVIEW_PARTIAL,
    ISSUE_DEVICE_OFFLINE,
    ISSUE_DEVICE_LEFT,
    ISSUE_REMOVAL_PENDING,
    ISSUE_REMOVAL_FAILED,
)


def issue_id(kind: str, entry_id: str, device: str | None = None) -> str:
    """The repair issue ID of `kind` for a hub (and one of its devices)."""
    base = f"{kind}_{entry_id}"
    return base if device is None else f"{base}_{device.replace(':', '_')}"


@callback
def async_delete_entry_issues(hass: HomeAssistant, entry_id: str) -> None:
    """Delete every repair issue of a hub (its config entry is removed)."""
    reg = ir.async_get(hass)
    for domain, ident in list(reg.issues):
        if domain == DOMAIN and f"_{entry_id}" in ident:
            ir.async_delete_issue(hass, DOMAIN, ident)


def definition_of(record: dict[str, Any]) -> str | None:
    """ID of the device's top non-generic definition layer, `None` for generic only."""
    layers = record.get("definition")
    if not isinstance(layers, list):
        return None
    for layer in reversed(layers):
        if isinstance(layer, dict) and layer.get("source") != "generic" and layer.get("id"):
            return str(layer["id"])
    return None


def trigger_subtype(hub: ZigbeeRsHub, record: dict[str, Any]) -> str:
    """Device-trigger subtype of an event entity.

    Its key, with the endpoint when the device has the key on several.
    """
    key = str(record.get("key") or "action")
    same = [
        e
        for e in hub.entities.values()
        if e.get("device") == record.get("device")
        and e.get("platform") == "event"
        and e.get("key") == key
        and not e.get("orphaned")
    ]
    return key if len(same) <= 1 else f"{key}_{record.get('endpoint')}"


def _hours(delta: timedelta) -> str:
    return f"{delta.total_seconds() / 3600:g}"


def _local(when: datetime | None) -> str:
    return dt_util.as_local(when).strftime("%Y-%m-%d %H:%M") if when else "-"


def store_state(store: dict[str, Any], was: str | None) -> Any:
    """`hub/system` `store.state` with the hub's hysteresis, as its `store` event has it.

    Before hub API 1.11 `hub/system` says `ok` below 80 %; the event goes
    back to `ok` only below 75 %: `ok` from 75 % up after `almost_full` or
    `full` is still `almost_full`. From 1.11 the hub reports the announced
    state itself (and its own `ok` after a fill between 75 and 80 % counts).
    """
    state = store.get("state")
    fill = store.get("fill_pct")
    if (
        state == "ok"
        and was in ("almost_full", "full")
        and isinstance(fill, (int, float))
        and not isinstance(fill, bool)
        and fill >= 75
    ):
        return "almost_full"
    return state


def _kib(n: Any) -> str:
    """Bytes as KiB, `?` when the hub does not tell."""
    if isinstance(n, (int, float)) and not isinstance(n, bool):
        return f"{round(n / 1024)} KiB"
    return "?"


def listed_without_definition(record: dict[str, Any]) -> bool:
    """Whether a device the catalog has no definition for is in the repair issue.

    Hubs before API 1.13 (no `support` in the record): every one. From 1.13
    only those generic support does not cover completely (`generic_partial`).
    """
    support = record.get("support")
    return support is None or support == "generic_partial"


def _hex(value: Any) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        return f"0x{value:04X}"
    return "?"


def gap_text(gap: Any, words: dict[str, str]) -> str:
    """One of a record's `support_gaps` in words (`words`: kind → template)."""
    if not isinstance(gap, dict):
        return str(gap)
    kind = str(gap.get("kind"))
    template = words.get(kind) or words.get("other") or "{kind}"
    try:
        return template.format(
            kind=kind,
            endpoint=gap.get("endpoint", "?"),
            cluster=_hex(gap.get("cluster")),
            attribute=_hex(gap.get("attribute")),
            manufacturer=_hex(gap.get("manufacturer")),
        )
    except (IndexError, KeyError, ValueError):
        return kind


def _model(record: dict[str, Any]) -> str:
    return " ".join(
        str(x) for x in (record.get("manufacturer"), record.get("model_id")) if x
    ) or str(record.get("id"))


def _long_removal(record: dict[str, Any]) -> bool:
    """A removal that may wait long for its device (a sleeping one)."""
    since, deadline = record.get("removal_since"), record.get("removal_deadline")
    if not isinstance(since, (int, float)) or not isinstance(deadline, (int, float)):
        return True
    return deadline - since > _REMOVAL_LONG_WAIT


def _radio_device(record: dict[str, Any]) -> bool:
    """A Zigbee or GP device (not a group device)."""
    return record.get("group") is None and not str(record.get("id", "")).startswith("grp:")


@dataclass(frozen=True, slots=True)
class _Facts:
    """What the events are derived from, per device."""

    name: str
    interview: str | None
    left: bool
    available: bool
    nwk: int | None
    definition: str | None

    @classmethod
    def of(cls, rec: dict[str, Any]) -> _Facts:
        nwk = rec.get("nwk")
        return cls(
            name=str(rec.get("name") or rec.get("model") or rec.get("id")),
            interview=rec.get("interview") if isinstance(rec.get("interview"), str) else None,
            left=rec.get("unavailable_reason") == "left",
            available=rec.get("available") is not False,
            nwk=nwk if isinstance(nwk, int) and not isinstance(nwk, bool) else None,
            definition=definition_of(rec),
        )


@dataclass(slots=True)
class _Presence:
    """The leave/rejoin events sent for a device."""

    kind: str
    # Monotonic times of the last ones.
    sent: list[float] = field(default_factory=list)
    # The window's end, when a change waits for it.
    timer: CALLBACK_TYPE | None = None


class HubMonitor:
    """Life-cycle events and repair issues of one hub."""

    def __init__(self, hass: HomeAssistant, hub: ZigbeeRsHub) -> None:
        """Monitor of `hub`."""
        self.hass = hass
        self.hub = hub
        self._devices: dict[str, _Facts] = {}
        # The definition before the running interview (none while joining).
        self._stable_definition: dict[str, str | None] = {}
        self._ha_ids: dict[str, str] = {}
        self._presence_sent: dict[str, _Presence] = {}
        # (issue kind, device) → since when its condition holds.
        self._since: dict[tuple[str, str], datetime] = {}
        # Refused definitions: one issue per device; devices without any:
        # one issue of the hub.
        self._catalog_issues: set[tuple[str, str]] = set()
        self._no_definition: set[str] = set()
        # The `support_gaps` kinds in words, in HA's language (read once).
        self._gap_words: dict[str, str] | None = None
        # Devices `definition_missing` was fired for (or that were missing
        # already at the first catalog status: no event for those).
        self._missing_fired: set[str] = set()
        self._missing_baseline = False
        self._issues: set[str] = set()
        self._catalog_recheck: CALLBACK_TYPE | None = None
        # Devices whose `devices/remove` from Home Assistant waits for its
        # answer (the answer decides what is shown), and those whose
        # removal Home Assistant asked for that wait for the device.
        self._removing: set[str] = set()
        self._asked: set[str] = set()
        # The last hub/system answer.
        self.system: dict[str, Any] | None = None
        # The host store's facts: `hub/system` `store`, its `state` (and
        # `error`) from the last `store` event (API 1.10).
        self.store: dict[str, Any] | None = None
        # `store` events seen: a `hub/system` answer read while one came is
        # older than the event's state.
        self._store_events = 0
        self._store_boot: Any = None
        # The last of the radio's restarts that are an issue.
        self._radio_restart: datetime | None = None
        self._store_reading = False

    @property
    def _entry_id(self) -> str:
        return self.hub.entry.entry_id

    # Set-up.

    @callback
    def async_start(self) -> list[CALLBACK_TYPE]:
        """Follow the catalog and check the timed issues; returns the cancellers."""
        self.hub.entry.async_create_task(
            self.hass, self._load_gap_words(), f"{DOMAIN} support gap words"
        )
        self._catalog_changed()
        return [
            self.hub.catalog.add_listener(self._catalog_changed),
            async_track_time_interval(self.hass, self._periodic, const.REPAIR_CHECK_INTERVAL),
            self._unloaded,
        ]

    @callback
    def _unloaded(self) -> None:
        if self._catalog_recheck is not None:
            self._catalog_recheck()
            self._catalog_recheck = None
        for presence in self._presence_sent.values():
            if presence.timer is not None:
                presence.timer()
                presence.timer = None
        # The crash issue stays (persistent, its dismissal kept); the others
        # are found again after the next set-up.
        for ident in self._issues:
            ir.async_delete_issue(self.hass, DOMAIN, ident)
        self._issues.clear()

    async def async_connected(self) -> None:
        """A (re)connection: who left meanwhile; the hub's reset reason and storage."""
        await self._remove_departed()
        events = self._store_events
        try:
            system = await self.hub.async_request("hub/system")
        except HomeAssistantError as err:
            _LOGGER.debug("hub/system failed: %s", err)
            return
        if isinstance(system, dict):
            self.system = system
            self._store_answer(system, events)
            if crash.supported(system):
                # The crash records' issues replace the reset reason's.
                ir.async_delete_issue(self.hass, DOMAIN, issue_id(ISSUE_HUB_CRASH, self._entry_id))
                await self.hub.crashes.async_refresh()
            else:
                self._check_crash(system)

    async def _remove_departed(self) -> None:
        """Devices that left while Home Assistant was not connected go from it too.

        A device missing from the hub's list is no reason: a hub withholds
        records it does not own, and after its network was restored it lists
        the devices as it hears them. The hub's network log has to say that the
        device left, last of all.
        """
        client = self.hub.client
        registry = self.hub.network.get("registry")
        if (
            not self.hub.devices
            or not isinstance(registry, dict)
            or registry.get("state") not in ("owned", "untagged")  # else withheld
            or not api_has(self.hub.info.get("api_version"), API_NETWORK_LOG)
            or not (missing := self._missing())
        ):
            return
        try:
            log = await self.hub.async_request("network/events")
        except HomeAssistantError as err:
            _LOGGER.debug("network/events failed: %s", err)
            return
        last = {
            e.get("device"): e
            for e in (log if isinstance(log, list) else [])
            if isinstance(e, dict)
            and e.get("event") in ("joined", "rejoined", "announced", "left")
            and e.get("decision") != "denied"
        }
        for dev_id in missing:
            event = last.get(dev_id, {})
            if (
                event.get("event") == "left"
                and event.get("rejoin") is not True
                and self.hub.client is client
                and dev_id not in self.hub.devices
            ):
                _LOGGER.info(
                    "%s (%s) left %s while Home Assistant was not connected",
                    self._name(dev_id, dev_id),
                    dev_id,
                    self.hub.display_name,
                )
                self.hub.removed_while_away(dev_id)

    @callback
    def _missing(self) -> list[str]:
        """The Zigbee devices HA has for this hub that the hub does not list."""
        reg = dr.async_get(self.hass)
        return [
            ident
            for dev in dr.async_entries_for_config_entry(reg, self._entry_id)
            for domain, ident in dev.identifiers
            if domain == DOMAIN and ident.startswith("zb:") and ident not in self.hub.devices
        ]

    # Hub events (after the hub applied them).

    @callback
    def on_event(self, event: dict[str, Any]) -> None:
        """One event of the hub's subscription."""
        topic = event.get("topic")
        if topic == "snapshot":
            self._snapshot()
        elif topic in ("device_added", "device_updated"):
            rec = event.get("device")
            if isinstance(rec, dict) and isinstance(rec.get("id"), str):
                self._device(rec, topic == "device_added")
        elif topic == "device_removed":
            self._removed(str(event.get("id")))
        elif topic == "device_removal":
            self._removal_outcome(event)
        elif topic == "interview_progress":
            self._interview_progress(event)
        elif topic == "resolution_changed":
            self._resolution_changed(event)
        elif topic == "entity_event":
            self._action(event)
        elif topic == "crash_updated":
            # Seen or cleared elsewhere (the hub's web UI).
            self.hub.entry.async_create_background_task(
                self.hass, self.hub.crashes.async_refresh(), f"{DOMAIN} hub/crash"
            )
        elif topic == "store":
            self._store_changed(event)

    @callback
    def _snapshot(self) -> None:
        # A (re)connection: the new baseline, without events. A device whose
        # removal waited or failed and that the hub no longer lists was
        # removed meanwhile: it goes from HA too. The records say which
        # removals still wait (the hub keeps them this run only).
        for dev_id in self._removal_devices() - set(self.hub.devices):
            self.hub.removed_while_away(dev_id)
        self._asked.clear()
        known = set(self._devices) | set(self._stable_definition)
        self._devices = {
            dev_id: _Facts.of(rec) for dev_id, rec in self.hub.devices.items() if _radio_device(rec)
        }
        for dev_id, facts in self._devices.items():
            if facts.interview != "in_progress":
                self._stable_definition[dev_id] = facts.definition
            self._ha_device_id(dev_id)
        for dev_id in known - set(self._devices):
            self._forget(dev_id)
        self._check_devices()
        self.network_read()

    @callback
    def _device(self, rec: dict[str, Any], added: bool) -> None:
        if not _radio_device(rec):
            return
        dev_id = rec["id"]
        new = _Facts.of(rec)
        old = self._devices.get(dev_id)
        self._devices[dev_id] = new
        self._ha_device_id(dev_id)
        if dev_id in self._no_definition:
            self._update_no_definition()  # renamed, disabled
        if old is None:
            if added:
                joined = new.interview == "in_progress"
                self._fire(dev_id, "device_joined" if joined else "device_added")
            # A joining device's definition is reported once it is interviewed.
            if new.interview != "in_progress":
                self._stable_definition[dev_id] = new.definition
        else:
            self._compare(dev_id, old, new)
        self._check_device(dev_id)

    @callback
    def _compare(self, dev_id: str, old: _Facts, new: _Facts) -> None:
        if new.left and not old.left:
            self._presence(dev_id, "device_left")
        elif old.left and not new.left:
            self._presence(dev_id, "device_rejoined")
        elif old.nwk is not None and new.nwk is not None and old.nwk != new.nwk:
            self._presence(dev_id, "device_rejoined", nwk=f"0x{new.nwk:04X}")
        if new.interview != old.interview:
            if new.interview == "in_progress":
                self._fire(dev_id, "interview_started")
            elif new.interview == "partial":
                self._fire(dev_id, "interview_partial")
            elif new.interview == "complete" and old.interview in ("in_progress", "partial"):
                self._fire(dev_id, "interview_complete")
                if new.definition is None:
                    self._recheck_catalog()
        self._definition_changed(dev_id, new)

    @callback
    def _definition_changed(self, dev_id: str, facts: _Facts) -> None:
        # Not while it is interviewed: its layers come and go.
        if facts.interview == "in_progress":
            return
        old = self._stable_definition.get(dev_id)
        self._stable_definition[dev_id] = facts.definition
        if facts.definition == old:
            return
        if facts.definition is not None:
            self._missing_fired.discard(dev_id)
            self._fire(dev_id, "definition_resolved", definition=facts.definition, previous=old)
        elif old is not None:
            self._fire(dev_id, "definition_removed", previous=old)

    @callback
    def _removed(self, dev_id: str) -> None:
        if dev_id in self._devices:
            self._fire(dev_id, "device_removed")
        self._forget(dev_id)

    @callback
    def _forget(self, dev_id: str) -> None:
        self._devices.pop(dev_id, None)
        self._stable_definition.pop(dev_id, None)
        self._missing_fired.discard(dev_id)
        self._ha_ids.pop(dev_id, None)
        self._asked.discard(dev_id)
        presence = self._presence_sent.pop(dev_id, None)
        if presence is not None and presence.timer is not None:
            presence.timer()
        for kind in _DEVICE_ISSUES:
            self._since.pop((kind, dev_id), None)
            self._catalog_issues.discard((kind, dev_id))
            self._delete(issue_id(kind, self._entry_id, dev_id))
        if dev_id in self._no_definition:
            self._no_definition.discard(dev_id)
            self._update_no_definition()

    @callback
    def _interview_progress(self, event: dict[str, Any]) -> None:
        dev_id = event.get("device")
        facts = self._devices.get(dev_id) if isinstance(dev_id, str) else None
        if facts is None or not isinstance(dev_id, str):
            return
        step = event.get("step")
        if step == "done" or facts.interview == "in_progress":
            return
        # The record says `in_progress` only with the next device_updated.
        self._devices[dev_id] = replace(facts, interview="in_progress")
        self._fire(dev_id, "interview_started", step=step if isinstance(step, str) else None)
        self._check_device(dev_id)

    @callback
    def _resolution_changed(self, event: dict[str, Any]) -> None:
        dev_id = event.get("device")
        facts = self._devices.get(dev_id) if isinstance(dev_id, str) else None
        if facts is None or not isinstance(dev_id, str):
            return
        new = replace(facts, definition=definition_of({"definition": event.get("layers")}))
        self._devices[dev_id] = new
        self._definition_changed(dev_id, new)

    @callback
    def _action(self, event: dict[str, Any]) -> None:
        uid = event.get("uid")
        rec = self.hub.entities.get(uid) if isinstance(uid, str) else None
        if rec is None or rec.get("platform") != "event":
            return
        dev_id = str(rec.get("device"))
        attributes = event.get("attributes")
        self.hass.bus.async_fire(
            EVENT_ACTION,
            {
                "device_id": self._ha_device_id(dev_id),
                "device": dev_id,
                "uid": uid,
                "entity_id": er.async_get(self.hass).async_get_entity_id("event", DOMAIN, uid),
                "type": str(event.get("event_type")),
                "subtype": trigger_subtype(self.hub, rec),
                "endpoint": rec.get("endpoint"),
                "attributes": attributes if isinstance(attributes, dict) else {},
            },
        )

    # Events on the bus.

    @callback
    def _registry_id(self, identifier: tuple[str, str]) -> str | None:
        dev = find_device(dr.async_get(self.hass), identifier, self._entry_id)
        return dev.id if dev else None

    @callback
    def owner_changed(self, dev_id: str) -> None:
        """The device moved to this hub in Home Assistant, or to another one.

        Its device entry may be another one, and only its hub's repair issues
        about it count.
        """
        if dev_id in self.hub.devices:  # else it was removed: its event has the ID
            self._ha_ids.pop(dev_id, None)
        self._check_device(dev_id)
        if dev_id in self._no_definition:
            self._update_no_definition()

    @callback
    def _ha_device_id(self, dev_id: str) -> str | None:
        if dev_id in self._ha_ids:
            return self._ha_ids[dev_id]
        if (ident := self._registry_id((DOMAIN, dev_id))) is not None:
            self._ha_ids[dev_id] = ident
        return ident

    @callback
    def _name(self, dev_id: str, fallback: str) -> str:
        """The device's name in HA (the user's, else the hub's)."""
        ident = self._ha_device_id(dev_id)
        dev = dr.async_get(self.hass).async_get(ident) if ident else None
        return (dev.name_by_user or dev.name or fallback) if dev else fallback

    @callback
    def _presence(self, dev_id: str, kind: str, **extra: Any) -> None:
        """A leave or rejoin (`kind`) of a device, rate-limited."""
        now = time.monotonic()
        window = const.EVENT_DEDUPE.total_seconds()
        presence = self._presence_sent.get(dev_id)
        if presence is not None:
            presence.sent = [t for t in presence.sent if now - t < window]
            if kind == presence.kind and presence.sent:
                return  # reported already (a rejoin with a new address)
            if len(presence.sent) >= _PRESENCE_BURST:
                # Flapping: the state when the window ends, if it differs.
                if presence.timer is None:
                    presence.timer = async_call_later(
                        self.hass,
                        presence.sent[0] + window - now,
                        partial(self._presence_due, dev_id),
                    )
                return
        self._send_presence(dev_id, kind, **extra)

    @callback
    def _send_presence(self, dev_id: str, kind: str, **extra: Any) -> None:
        presence = self._presence_sent.setdefault(dev_id, _Presence(kind))
        presence.kind = kind
        presence.sent.append(time.monotonic())
        if presence.timer is not None:
            presence.timer()
            presence.timer = None
        self._fire(dev_id, kind, **extra)

    @callback
    def _presence_due(self, dev_id: str, _now: datetime) -> None:
        presence = self._presence_sent.get(dev_id)
        facts = self._devices.get(dev_id)
        if presence is None:
            return
        presence.timer = None
        if facts is None:
            return
        kind = "device_left" if facts.left else "device_rejoined"
        if kind != presence.kind:
            self._send_presence(dev_id, kind)

    @callback
    def _fire(self, dev_id: str, kind: str, **extra: Any) -> None:
        facts = self._devices.get(dev_id)
        self.hass.bus.async_fire(
            EVENT_HUB,
            {
                "device_id": self._ha_device_id(dev_id),
                "device": dev_id,
                "name": self._name(dev_id, facts.name if facts else dev_id),
                "type": kind,
                "config_entry_id": self._entry_id,
                **{k: v for k, v in extra.items() if v is not None},
            },
        )

    # Repair issues.

    @callback
    def _create(
        self,
        kind: str,
        device: str | None,
        placeholders: dict[str, str],
        *,
        fixable: bool = False,
        severity: ir.IssueSeverity = ir.IssueSeverity.WARNING,
    ) -> None:
        ident = issue_id(kind, self._entry_id, device)
        self._issues.add(ident)
        data: dict[str, str | int | float | None] = {"entry_id": self._entry_id}
        if device is not None:
            data["device"] = device
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ident,
            data=data,
            is_fixable=fixable,
            severity=severity,
            translation_key=kind,
            translation_placeholders={"hub": self.hub.display_name, **placeholders},
        )

    @callback
    def _delete(self, ident: str) -> None:
        self._issues.discard(ident)
        ir.async_delete_issue(self.hass, DOMAIN, ident)

    @callback
    def _periodic(self, _now: datetime) -> None:
        # The records are stale while the hub is away.
        if self.hub.connected:
            self._check_devices()
            self._check_radio()
            if self.store is not None and not self._store_reading:
                # The hub sends no `store` event while its state holds, and
                # `hub/system` read at a connection inside its hysteresis
                # (from 75 % up) may have said `ok`.
                self.hub.entry.async_create_background_task(
                    self.hass, self._refresh_store(), f"{DOMAIN} hub/system store"
                )

    @callback
    def _check_devices(self) -> None:
        for dev_id in self._devices:
            self._check_device(dev_id)
        # Issues of devices that went while HA was not listening.
        prefixes = tuple(issue_id(kind, self._entry_id) + "_" for kind in _DEVICE_ISSUES)
        known = {
            issue_id(kind, self._entry_id, dev_id)
            for dev_id in self._devices
            for kind in _DEVICE_ISSUES
        }
        for domain, ident in list(ir.async_get(self.hass).issues):
            if domain == DOMAIN and ident.startswith(prefixes) and ident not in known:
                self._delete(ident)

    @callback
    def _check_device(self, dev_id: str) -> None:
        facts = self._devices.get(dev_id)
        rec = self.hub.devices.get(dev_id)
        if facts is None or rec is None:
            return
        enabled = rec.get("disabled") is not True and self.hub.owns(dev_id)
        now = dt_util.utcnow()
        name = {"name": self._name(dev_id, facts.name)}
        self._timed(
            ISSUE_INTERVIEW_PARTIAL,
            dev_id,
            enabled and facts.interview == "partial",
            const.REPAIR_INTERVIEW_PARTIAL,
            now,
            None,
            {**name, "hours": _hours(const.REPAIR_INTERVIEW_PARTIAL)},
            fixable=True,
        )
        self._timed(
            ISSUE_DEVICE_LEFT,
            dev_id,
            enabled and facts.left,
            const.REPAIR_DEVICE_LEFT,
            now,
            None,
            name,
        )
        last_seen = self.hub.hub_time(rec.get("last_seen"))
        self._timed(
            ISSUE_DEVICE_OFFLINE,
            dev_id,
            enabled and not facts.available and not facts.left,
            const.REPAIR_DEVICE_OFFLINE,
            now,
            last_seen,
            {
                **name,
                "hours": _hours(const.REPAIR_DEVICE_OFFLINE),
                "last_seen": _local(last_seen),
            },
        )
        self._check_removal(dev_id, rec)

    @callback
    def _timed(
        self,
        kind: str,
        dev_id: str,
        active: bool,
        after: timedelta,
        now: datetime,
        since: datetime | None,
        placeholders: dict[str, str],
        *,
        fixable: bool = False,
    ) -> None:
        """Issue `kind` of a device once its condition held for `after`."""
        key = (kind, dev_id)
        ident = issue_id(kind, self._entry_id, dev_id)
        if not active:
            self._since.pop(key, None)
            self._delete(ident)
            return
        if key not in self._since:
            start = since or now
            # Shown before HA restarted: it still holds since then.
            if (issue := ir.async_get(self.hass).async_get_issue(DOMAIN, ident)) is not None:
                start = min(start, issue.created)
            self._since[key] = start
        if now - self._since[key] >= after:
            self._create(kind, dev_id, placeholders, fixable=fixable)

    @callback
    def restarted_interview(self, dev_id: str) -> None:
        """A re-interview was asked for: the partial interview's time starts over."""
        self._since.pop((ISSUE_INTERVIEW_PARTIAL, dev_id), None)
        self._delete(issue_id(ISSUE_INTERVIEW_PARTIAL, self._entry_id, dev_id))

    # Device removal (API 1.6: the device is asked to leave and stays until
    # it confirms; a sleeping device's request waits until it wakes up).

    @callback
    def removal_requested(self, dev_id: str) -> None:
        """Home Assistant sends `devices/remove`: its answer decides what is shown."""
        self._removing.add(dev_id)

    @callback
    def removal_answered(
        self, dev_id: str, answer: dict[str, Any] | None, error: HubError | None = None
    ) -> None:
        """The answer to Home Assistant's `devices/remove`, or its error."""
        self._removing.discard(dev_id)
        status = answer.get("status") if answer is not None else None
        if status == "removing":
            assert answer is not None
            if dev_id in self.hub.devices:
                self._asked.add(dev_id)
                self._removal_pending(dev_id, answer.get("deadline"))
        elif isinstance(error, HubApiError) and error.code == "remove_failed":
            self._removal_failed(dev_id, error.message)
        elif answer is not None:
            # Removed (the hub forgets it) or cancelled (it stays).
            self._clear_removal(dev_id)
        else:
            # No answer: the record tells.
            self._check_device(dev_id)

    @callback
    def _removal_devices(self) -> set[str]:
        """Devices whose removal Home Assistant waits for or shows (an issue)."""
        devices = set(self._asked)
        prefixes = tuple(
            issue_id(kind, self._entry_id) + "_"
            for kind in (ISSUE_REMOVAL_PENDING, ISSUE_REMOVAL_FAILED)
        )
        for (domain, ident), issue in ir.async_get(self.hass).issues.items():
            dev_id = (issue.data or {}).get("device")
            if domain == DOMAIN and ident.startswith(prefixes) and isinstance(dev_id, str):
                devices.add(dev_id)
        return devices

    @callback
    def _removal_outcome(self, event: dict[str, Any]) -> None:
        """`device_removal`: how a removal ended (removed, failed, cancelled)."""
        dev_id = event.get("device")
        if not isinstance(dev_id, str) or dev_id in self._removing:
            return  # Home Assistant's own request: its answer follows
        status = event.get("status")
        if status == "remove_failed":
            self._removal_failed(dev_id, str(event.get("message") or event.get("reason") or ""))
        elif status == "removed":
            self._clear_removal(dev_id)
            # `device_removed` follows; the device goes from HA at once.
            self.hub.device_gone(dev_id)
        elif status == "cancelled":
            self._clear_removal(dev_id)

    @callback
    def _check_removal(self, dev_id: str, rec: dict[str, Any]) -> None:
        """The removal issues from the device record (`removal`, API 1.6)."""
        if dev_id in self._removing:
            return
        state = rec.get("removal")
        if state == "remove_failed":
            message = rec.get("removal_message") or rec.get("removal_reason") or ""
            self._removal_failed(dev_id, str(message))
        elif state == "removing" and (dev_id in self._asked or _long_removal(rec)):
            self._removal_pending(dev_id, rec.get("removal_deadline"))
        elif state == "removing" or dev_id not in self._asked:
            self._delete(issue_id(ISSUE_REMOVAL_PENDING, self._entry_id, dev_id))
            self._delete(issue_id(ISSUE_REMOVAL_FAILED, self._entry_id, dev_id))
        # Else Home Assistant's request answered `removing` before the
        # record's update arrived.

    @callback
    def _removal_pending(self, dev_id: str, deadline: Any) -> None:
        if dev_id not in self.hub.devices:
            return
        self._delete(issue_id(ISSUE_REMOVAL_FAILED, self._entry_id, dev_id))
        self._create(
            ISSUE_REMOVAL_PENDING,
            dev_id,
            {
                "name": self.removal_name(dev_id),
                "deadline": self.removal_deadline(deadline),
            },
            fixable=True,
        )

    @callback
    def _removal_failed(self, dev_id: str, message: str) -> None:
        if dev_id not in self.hub.devices:
            return
        self._delete(issue_id(ISSUE_REMOVAL_PENDING, self._entry_id, dev_id))
        self._create(
            ISSUE_REMOVAL_FAILED,
            dev_id,
            {"name": self.removal_name(dev_id), "message": message or "-"},
            fixable=True,
            severity=ir.IssueSeverity.ERROR,
        )

    @callback
    def _clear_removal(self, dev_id: str) -> None:
        self._asked.discard(dev_id)
        self._delete(issue_id(ISSUE_REMOVAL_PENDING, self._entry_id, dev_id))
        self._delete(issue_id(ISSUE_REMOVAL_FAILED, self._entry_id, dev_id))

    @callback
    def removal_name(self, dev_id: str) -> str:
        """The device's name in HA, for the removal's issues and errors."""
        facts = self._devices.get(dev_id)
        rec = self.hub.devices.get(dev_id) or {}
        fallback = facts.name if facts else str(rec.get("name") or rec.get("model") or dev_id)
        return self._name(dev_id, fallback)

    def removal_deadline(self, deadline: Any) -> str:
        """A removal's deadline (hub time) as local time."""
        return _local(self.hub.hub_time(deadline))

    # The radio (API 1.19).

    @callback
    def network_read(self) -> None:
        """`network/info` was read: its `stack`, the restarts as seconds ago."""
        stack = self.hub.network.get("stack")
        last, before = (
            (stack.get("last_restart_s"), stack.get("previous_restart_s"))
            if isinstance(stack, dict)
            else (None, None)
        )
        self._radio_restart = None
        if (
            isinstance(last, int)
            and isinstance(before, int)
            and before - last <= _RADIO_RESTARTS_WITHIN
        ):
            self._radio_restart = dt_util.utcnow() - timedelta(seconds=last)
        self._check_radio()

    @callback
    def _check_radio(self) -> None:
        last = self._radio_restart
        if last is None or dt_util.utcnow() - last > _RADIO_ISSUE_FOR:
            self._delete(issue_id(ISSUE_RADIO_STACK, self._entry_id))
            return
        self._create(
            ISSUE_RADIO_STACK,
            None,
            {
                "restarts": str(self.hub.network["stack"].get("restarts")),
                "last": _local(last),
                "url": _HUB_ISSUES_URL,
            },
        )

    # The hub's storage (API 1.10).

    @callback
    def _check_store(self, store: Any) -> None:
        """The host store's issue: `almost_full`, `full`, `unavailable` or `error`; none for `ok`."""
        self.store = store if isinstance(store, dict) else None
        wanted = _STORE_ISSUES.get(str((self.store or {}).get("state")))
        for kind, _severity in _STORE_ISSUES.values():
            if wanted is None or kind != wanted[0]:
                self._delete(issue_id(kind, self._entry_id))
        if wanted is None or self.store is None:
            return
        kind, severity = wanted
        fill = self.store.get("fill_pct")
        refused = self.store.get("refused")
        self._create(
            kind,
            None,
            {
                "fill_pct": str(fill) if isinstance(fill, (int, float)) else "?",
                "used": _kib(self.store.get("used_bytes")),
                "capacity": _kib(self.store.get("capacity_bytes")),
                "refused": str(refused) if isinstance(refused, int) else "0",
                "error": str(
                    self.store.get("compaction_error") or self.store.get("error") or "unknown error"
                ),
            },
            severity=severity,
        )

    @callback
    def _store_changed(self, event: dict[str, Any]) -> None:
        """A `store` event: its state's issue at once, the bytes from `hub/system` after."""
        self._store_events += 1
        store = {**(self.store or {}), **{k: v for k, v in event.items() if k != "topic"}}
        if "error" not in event:
            store.pop("error", None)
        self._check_store(store)
        if not self._store_reading:
            self.hub.entry.async_create_background_task(
                self.hass, self._refresh_store(), f"{DOMAIN} hub/system store"
            )

    async def _refresh_store(self) -> None:
        """`hub/system` again, for its `store`."""
        self._store_reading = True
        try:
            # Read until no event came meanwhile: the bytes are then the
            # newest (an event during a read keeps its own state).
            for _ in range(3):
                events = self._store_events
                try:
                    system = await self.hub.async_request("hub/system")
                except HomeAssistantError as err:
                    _LOGGER.debug("hub/system failed: %s", err)
                    return
                if not isinstance(system, dict):
                    return
                self.system = system
                self._store_answer(system, events)
                if events == self._store_events:
                    return
        finally:
            self._store_reading = False

    @callback
    def _store_answer(self, system: dict[str, Any], events: int) -> None:
        """`hub/system`'s `store`, asked for when `events` `store` events had come.

        A `store` event since then is newer than the answer's state: the
        event's state stays, the answer gives the bytes. Else the answer's
        state counts: from hub API 1.11 as it is (the hub's own announced
        state), before with the hub's hysteresis from the state before (none
        after the hub restarted: its `boot_id` changed).
        """
        store = system.get("store")
        if not isinstance(store, dict):
            self._check_store(None)
            return
        boot = system.get("boot_id")
        restarted = boot is not None and self._store_boot is not None and boot != self._store_boot
        self._store_boot = boot
        if events != self._store_events and self.store is not None:
            state = self.store.get("state")
            store = {**store, "state": state}
            if state in ("unavailable", "error"):
                store["error"] = self.store.get("error", store.get("error"))
            else:
                store.pop("error", None)
        elif not self.hub.store_state_announced:
            was = None if restarted else (self.store or {}).get("state")
            store = {**store, "state": store_state(store, was)}
        self._check_store(store)

    @callback
    def _check_crash(self, system: dict[str, Any]) -> None:
        reason = system.get("reset_reason")
        if not isinstance(reason, int) or isinstance(reason, bool):
            return  # a hub that does not tell (hubctl)
        ident = issue_id(ISSUE_HUB_CRASH, self._entry_id)
        crash = CRASH_REASONS.get(reason)
        if crash is None:
            # A clean restart since.
            ir.async_delete_issue(self.hass, DOMAIN, ident)
            return
        uptime = system.get("uptime_s")
        boot = (
            dt_util.utcnow() - timedelta(seconds=uptime)
            if isinstance(uptime, (int, float)) and not isinstance(uptime, bool)
            else None
        )
        boot_ts = boot.timestamp() if boot else None
        existing = ir.async_get(self.hass).async_get_issue(DOMAIN, ident)
        known = (existing.data or {}).get("boot") if existing else None
        same = existing is not None and (
            boot_ts is None
            or (isinstance(known, (int, float)) and abs(known - boot_ts) < _SAME_BOOT)
        )
        if same:
            return  # reported (and maybe dismissed) already
        if existing is not None:
            # Another crash: shown again even if the last one was dismissed.
            ir.async_delete_issue(self.hass, DOMAIN, ident)
        text = f"{crash} (reset reason {reason})"
        self.hass.bus.async_fire(
            EVENT_HUB,
            {
                "device_id": self._registry_id(self.hub.hub_identifier),
                "device": None,
                "name": self.hub.entry.title,
                "type": "hub_crashed",
                "config_entry_id": self._entry_id,
                "reason": text,
            },
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ident,
            data={"entry_id": self._entry_id, "boot": boot_ts},
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_HUB_CRASH,
            translation_placeholders={
                "hub": self.hub.display_name,
                "reason": text,
                "boot": _local(boot),
            },
        )

    # Catalog.

    @callback
    def _recheck_catalog(self) -> None:
        if not self.hub.catalog.supported or self._catalog_recheck is not None:
            return

        @callback
        def recheck(_now: datetime) -> None:
            self._catalog_recheck = None
            self.hub.entry.async_create_background_task(
                self.hass, self._refresh_catalog(), f"{DOMAIN} catalog status"
            )

        self._catalog_recheck = async_call_later(self.hass, _CATALOG_RECHECK, recheck)

    async def _refresh_catalog(self) -> None:
        try:
            await self.hub.catalog.async_refresh()
        except HubError as err:
            _LOGGER.debug("catalog/status failed: %s", err)

    @callback
    def _catalog_changed(self) -> None:
        cat = self.hub.catalog
        failed = issue_id(ISSUE_CATALOG_FAILED, self._entry_id)
        if cat.last_error:
            self._create(ISSUE_CATALOG_FAILED, None, {"error": cat.last_error}, fixable=True)
        else:
            self._delete(failed)
        if cat.supported is False:
            present: set[tuple[str, str]] = set()
        elif cat.status is None:
            return
        else:
            present = self._missing_definitions(cat.status.get("missing"))
        for kind, dev_id in self._catalog_issues - present:
            self._delete(issue_id(kind, self._entry_id, dev_id))
        self._catalog_issues = {k for k in present if k[0] != ISSUE_NO_DEFINITION}
        self._no_definition = {d for k, d in present if k == ISSUE_NO_DEFINITION}
        self._update_no_definition()

    async def _load_gap_words(self) -> None:
        prefix = f"component.{DOMAIN}.selector.support_gap.options."
        try:
            strings = await async_get_translations(
                self.hass, self.hass.config.language, "selector", {DOMAIN}
            )
        except HomeAssistantError as err:
            _LOGGER.debug("support gap translations: %s", err)
            strings = {}
        self._gap_words = {
            k.removeprefix(prefix): v for k, v in strings.items() if k.startswith(prefix)
        }
        self._update_no_definition()

    @callback
    def _update_no_definition(self) -> None:
        """The issue listing the devices without a definition."""
        words = self._gap_words
        if words is None:
            return  # _load_gap_words updates it
        devices = sorted(
            (
                self._name(dev_id, str(rec.get("name") or rec.get("model") or dev_id)),
                _model(rec),
                "; ".join(gap_text(g, words) for g in gaps)
                if isinstance(gaps := rec.get("support_gaps"), list)
                else "",
            )
            for dev_id in self._no_definition
            if (rec := self.hub.devices.get(dev_id)) is not None
            and rec.get("disabled") is not True
            and self.hub.owns(dev_id)
            and listed_without_definition(rec)
        )
        ident = issue_id(ISSUE_NO_DEFINITION, self._entry_id)
        if not devices:
            self._delete(ident)
            return
        lines = [
            f"- {name} ({model})" + (f": {gaps}" if gaps else "")
            for name, model, gaps in devices[:_LIST_MAX]
        ]
        if len(devices) > _LIST_MAX:
            lines.append("- …")
        self._create(
            ISSUE_NO_DEFINITION, None, {"count": str(len(devices)), "devices": "\n".join(lines)}
        )

    @callback
    def _missing_definitions(self, missing: Any) -> set[tuple[str, str]]:
        """Devices the catalog has no definition for (`missing` of catalog/status)."""
        present: set[tuple[str, str]] = set()
        for item in missing if isinstance(missing, list) else []:
            if not isinstance(item, dict):
                continue
            dev_id = item.get("device")
            rec = self.hub.devices.get(dev_id) if isinstance(dev_id, str) else None
            if rec is None or not isinstance(dev_id, str) or definition_of(rec) is not None:
                continue
            refused = [str(r) for r in item.get("refused") or [] if r]
            shards = item.get("shards")
            if refused:
                kind = ISSUE_DEFINITION_REFUSED
            elif isinstance(shards, list) and not shards and not item.get("recheck"):
                kind = ISSUE_NO_DEFINITION
            else:
                continue  # shards still to fetch
            present.add((kind, dev_id))
            if kind == ISSUE_DEFINITION_REFUSED and rec.get("disabled") is not True:
                name = self._name(dev_id, str(rec.get("name") or rec.get("model") or dev_id))
                self._create(
                    kind,
                    dev_id,
                    {"name": name, "model": _model(rec), "reason": "; ".join(refused)},
                )
            if dev_id not in self._missing_fired:
                self._missing_fired.add(dev_id)
                if self._missing_baseline:
                    self._fire(dev_id, "definition_missing", reason="; ".join(refused) or None)
        self._missing_baseline = True
        return present
