"""Connection, state store and HA registry sync for one hub."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
from datetime import UTC, datetime, timedelta
import inspect
import logging
import re
import time
from typing import Any

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)

from . import const, link_keys
from .alarm import AlarmPanel
from .api import (
    API_NETWORK,
    API_REMOVAL_WAIT,
    API_STORE_ANNOUNCED,
    CannotConnect,
    HubApiError,
    HubClient,
    HubError,
    InvalidAuth,
    UnsupportedApi,
    api_has,
    hub_url,
)
from .backup import BackupManager
from .catalog import CatalogUpdater
from .const import COMMAND_TIMEOUT, CONF_PATH, CONF_SYNC_TIME_ZONE, DEFAULT_PATH, DOMAIN, TOPICS
from .crash import CrashReports
from .hub_settings import HubSettings
from .monitor import ISSUE_UNSUPPORTED_API, HubMonitor, issue_id
from .net_health import NetworkHealth
from .ota import OtaIndex, OtaStreams
from .owners import GROUP_DEVICES, async_owners, device_entry_ids, find_device
from .time_zone import posix_tz, zone_name
from .topology import TopologyMap

_LOGGER = logging.getLogger(__name__)

SNAPSHOT_TIMEOUT = 15.0

type Listener = Callable[[], None]
type EventListener = Callable[[dict[str, Any]], None]
type PlatformAdder = Callable[[list[dict[str, Any]]], None]
type AutomationAdder = Callable[[list[str]], None]

_HAS_VIA_DEVICE_ID = (
    "via_device_id" in inspect.signature(dr.DeviceRegistry.async_get_or_create).parameters
)


class RemovalIncomplete(HomeAssistantError):
    """A device's removal waits for it (asleep) or failed: it stays for now."""


class ListedElsewhere(HomeAssistantError):
    """A device was removed from its hub; another hub still lists it and has it now."""


async def async_fetch_info(client: HubClient) -> dict[str, Any]:
    """`hub/info`, or what `auth_ok` tells on hubs without it."""
    try:
        info = await client.request("hub/info")
    except HubApiError as err:
        if err.code not in ("invalid_format", "unsupported"):
            raise
        info = None
    if not isinstance(info, dict):
        info = {}
    hello = client.hello
    info.setdefault("name", hello.get("hub"))
    info.setdefault("api_version", hello.get("api_version"))
    info.setdefault("features", hello.get("features", []))
    return info


# Hub timestamps below this (2001-09-09) count seconds since the hub's boot:
# its clock is not synchronised yet (network/info `time`, API 1.1).
_EPOCH_FLOOR = 1e9


def automation_key(rule_id: str) -> str:
    """Listener key of an automation's entities (never an entity uid)."""
    return f"automation/{rule_id}"


def hub_version(info: dict[str, Any]) -> str | None:
    """Firmware version of `hub/info`.

    `version` (API 1.20), else from the name: `zigbee-rs-hub 0.2.4`, `zigbee-rs-hub 0.3.0 (board)`.
    """
    if version := info.get("version"):
        return str(version)
    for word in str(info.get("name") or "").split():
        if word[:1].isdigit():
            return word
    return None


_HUB_NAME = re.compile(r"zigbee-rs-hub v?(\d\S*)")
_DOTTED = re.compile(r"\d+(?:\.\d+)+(?:-[0-9A-Za-z.]+)?")
_BUILD_DATE = re.compile(r"\b\d{8}\b")


def stack_label(product: Any, fw: Any) -> str | None:
    """The radio's Zigbee stack and its version, as short as people name it.

    `fw` per backend: `0.1.15` (zigbee-rs NCP), `EmberZNet 9.1.0.0 build 0`
    (the product is empty there), `Z-Stack 3.x.0 20240710 (MT 2.7.2, transport 2)`.
    """
    product = product.strip() if isinstance(product, str) else ""
    fw = fw.strip() if isinstance(fw, str) else ""
    pattern = _DOTTED
    if fw.startswith("EmberZNet"):
        name = "EmberZNet"
    elif fw.startswith("Z-Stack") or product.startswith("Z-Stack"):
        name, pattern = "Z-Stack ZNP", _BUILD_DATE
    elif product.lower().replace("-", " ") == "zigbee rs ncp":
        name = "zigbee-rs NCP"
    else:
        name = product
    if not name:
        return None
    version = pattern.search(fw)
    return f"{name} {version.group(0)}" if version else name


class ZigbeeRsHub:
    """One hub: a persistent WebSocket client with reconnect and the hub's model."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, session: aiohttp.ClientSession
    ) -> None:
        """Hub for a config entry."""
        self.hass = hass
        self.entry = entry
        self._session = session
        self.url = hub_url(
            entry.data[CONF_HOST],
            entry.data[CONF_PORT],
            entry.data.get(CONF_PATH, DEFAULT_PATH),
        )
        self.client: HubClient | None = None
        self.connected = False
        self.info: dict[str, Any] = {}
        # `firmware/status` answered while hub/info listed no `maintenance` (hub 0.6.0
        # before its NCP session is up): the hub firmware entity needs no wait for it.
        self.firmware_api = False
        self.devices: dict[str, dict[str, Any]] = {}
        self.entities: dict[str, dict[str, Any]] = {}
        self.states: dict[str, dict[str, Any]] = {}
        self.seq = 0
        # network/info and the `network` topic (API 1.1); empty before.
        self.network: dict[str, Any] = {}
        self.permit_join_until: datetime | None = None
        self._clock_offset: float | None = None
        self._snapshot = asyncio.Event()
        self._snapshot_seq = 0
        # The last join of each device seen, and the client whose Green Power
        # topic is followed (its pairing window, the seq of its snapshot).
        self._joins: dict[str, tuple[Any, ...]] = {}
        self._gp_client: HubClient | None = None
        self._gp_open = False
        self._gp_seq = 0
        self._listeners: dict[str, list[Listener]] = {}
        self._event_listeners: dict[str, list[EventListener]] = {}
        self._hub_listeners: list[Listener] = []
        self._adders: dict[str, PlatformAdder] = {}
        self._created: set[str] = set()
        # Devices HA's own "Delete device" removes from the registry.
        self._ha_removed: set[str] = set()
        self._stopping = False
        self._hub_device_id: str | None = None
        # The radio's part of the hub device's model, the last one known.
        self._stack: str | None = None
        # Local automations of the hub (API 1.3), by rule ID.
        self.automations: dict[str, dict[str, Any]] = {}
        self._automation_adders: dict[str, AutomationAdder] = {}
        self._automations_created: set[tuple[str, str]] = set()
        self.catalog = CatalogUpdater(hass, self, session)
        # OTA Upgrade server (hub/info `ota`): ota/devices/list records.
        self.ota: dict[str, dict[str, Any]] = {}
        self.ota_settings: dict[str, Any] = {}
        self.ota_index = OtaIndex(session)
        self.ota_streams = OtaStreams(self, hass.config.path(".storage", f"{DOMAIN}_ota"))
        self._ota_adder: Callable[[list[str]], None] | None = None
        self._ota_created: set[str] = set()
        # Life-cycle events on HA's bus and the repair issues (monitor.py).
        self.monitor = HubMonitor(hass, self)
        # The hub's crash records and their repair issues (API 1.7).
        self.crashes = CrashReports(hass, self)
        # Device-level entities of the integration (health sensors).
        self._device_listeners: list[Callable[[str], None]] = []
        self.settings = HubSettings(self)
        self.topology = TopologyMap(self)
        # Each device's link and the network's score (API 1.11).
        self.net_health = NetworkHealth(self)
        # Which hub a device several hubs list belongs to.
        self.owners = async_owners(hass)
        # The alarm panel keypads talk to (API 1.16).
        self.alarm = AlarmPanel(self)
        # Every subscription event, for the backups' change detection.
        self._topic_listeners: list[EventListener] = []
        self.backups = BackupManager(hass, self)

    # Identity

    @property
    def hub_identifier(self) -> tuple[str, str]:
        """Device registry identifier of the hub itself."""
        return (DOMAIN, f"hub_{self.entry.entry_id}")

    @property
    def display_name(self) -> str:
        """The hub as people name it, in repair issues.

        Its device's name as the user set it, else the config entry's title,
        unless that is the address a manual set-up put there, the current
        or an earlier one (then `zigbee-rs hub`).
        """
        dev = self._hub_device_id and dr.async_get(self.hass).async_get(self._hub_device_id)
        if dev and dev.name_by_user:
            return dev.name_by_user
        title = self.entry.title
        if not title or const.is_default_title(title):
            return const.HUB_NAME
        return title

    @property
    def supports_network(self) -> bool:
        """API 1.1: network/info and the `network` topic."""
        return api_has(self.info.get("api_version"), API_NETWORK)

    @property
    def supports_automations(self) -> bool:
        """Local automations on the hub (API 1.3: `automations` in hub/info)."""
        return isinstance(self.info.get("automations"), dict)

    @property
    def supports_ota(self) -> bool:
        """The hub is an OTA Upgrade server (`ota` in hub/info)."""
        return isinstance(self.info.get("ota"), dict)

    @property
    def supports_removal_wait(self) -> bool:
        """API 1.6: `devices/remove` waits for the device (`removing`, `cancel`)."""
        return api_has(self.info.get("api_version"), API_REMOVAL_WAIT)

    @property
    def store_state_announced(self) -> bool:
        """API 1.11: `hub/system` `store.state` is the state the `store` events announced."""
        return api_has(self.info.get("api_version"), API_STORE_ANNOUNCED)

    @property
    def ota_store(self) -> bool:
        """The hub stores uploaded images (8 MB); else images are streamed."""
        return self.supports_ota and self.info["ota"].get("store") is not False

    @property
    def coordinator_ieee(self) -> str | None:
        """Coordinator IEEE (hub/info), if the hub tells it."""
        ieee = self.info.get("coordinator_ieee")
        return ieee if isinstance(ieee, str) and ieee else None

    @property
    def online(self) -> bool:
        """The connection is up (from before its snapshot on): the records are current."""
        return self.client is not None and not self.client.closed.is_set()

    @property
    def stopping(self) -> bool:
        """The entry is unloading: no reconnect follows."""
        return self._stopping

    # Connection

    async def async_connect(self) -> None:
        """Connect, authenticate, load the identity and the snapshot."""
        client = HubClient(self._session, self.url, self.entry.data[CONF_TOKEN], self._on_closed)
        client.on_message = self._on_message
        unsupported = issue_id(ISSUE_UNSUPPORTED_API, self.entry.entry_id)
        try:
            await client.connect()
        except UnsupportedApi as err:
            _LOGGER.warning(
                "The zigbee-rs hub at %s speaks API %s; this integration speaks %s",
                self.url,
                err.version,
                err.supported,
            )
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                unsupported,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=ISSUE_UNSUPPORTED_API,
                translation_placeholders={
                    "hub": self.display_name,
                    "version": err.version,
                    "supported": err.supported,
                },
            )
            raise
        ir.async_delete_issue(self.hass, DOMAIN, unsupported)
        try:
            self.info = await async_fetch_info(client)
            self._snapshot = asyncio.Event()
            self.client = client
            topics = list(TOPICS)
            if self.supports_network:
                topics.append("network")
            if self.supports_automations:
                topics.append("automations")
            if self.supports_ota:
                topics.append("ota")
            await client.subscribe(topics, self._on_event)
            async with asyncio.timeout(SNAPSHOT_TIMEOUT):
                waits = {
                    asyncio.ensure_future(self._snapshot.wait()),
                    asyncio.ensure_future(client.closed.wait()),
                }
                try:
                    await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for w in waits:
                        w.cancel()
            if not self._snapshot.is_set():
                raise CannotConnect("connection closed before the snapshot")
            if self.supports_automations:
                await self._load_automations(client)
            await self.catalog.async_connected(client)
            await self.settings.async_connected(client)
            await self.topology.async_connected(client)
            await self.net_health.async_connected(client)
            await self.alarm.async_connected(client)
            await self._probe_firmware(client)
            # The steps after the snapshot take a failed request in their
            # stride, and `_on_closed` leaves a close while connecting to us:
            # a connection lost meanwhile must not end up `connected`.
            if client.closed.is_set():
                raise CannotConnect("connection closed while connecting")
        except TimeoutError as err:
            await client.close()
            self.client = None
            raise CannotConnect("no snapshot from the hub") from err
        except BaseException:
            await client.close()
            self.client = None
            raise
        self.connected = True
        if self.supports_ota:
            await self._async_load_ota()
            self.entry.async_create_background_task(
                self.hass, self.ota_streams.resume(), f"{DOMAIN} OTA streams"
            )
        self._update_hub_device()
        await self.async_sync_time_zone()
        self.entry.async_create_background_task(
            self.hass, self.monitor.async_connected(), f"{DOMAIN} hub/system"
        )
        _LOGGER.debug(
            "Connected to %s: %d devices, %d entities",
            self.url,
            len(self.devices),
            len(self.entities),
        )
        self._notify_all()

    @callback
    def _on_closed(self) -> None:
        # Failures while connecting are handled by the caller.
        if self._stopping or not self.connected:
            return
        _LOGGER.info("Connection to the zigbee-rs hub at %s lost", self.url)
        self.connected = False
        self._notify_all()
        self.entry.async_create_background_task(self.hass, self._reconnect(), f"{DOMAIN} reconnect")

    async def _reconnect(self) -> None:
        delay = const.RECONNECT_MIN
        while not self._stopping:
            await asyncio.sleep(delay)
            if self._stopping:
                return
            try:
                await self.async_connect()
            except InvalidAuth:
                _LOGGER.warning("The zigbee-rs hub refused the token")
                self.entry.async_start_reauth(self.hass)
                return
            except HubError as err:
                _LOGGER.debug("Reconnect to %s failed: %s", self.url, err)
                delay = min(delay * 2, const.RECONNECT_MAX)
            else:
                _LOGGER.info("Reconnected to the zigbee-rs hub at %s", self.url)
                return

    async def async_stop(self) -> None:
        """Close the connection for good."""
        self._stopping = True
        self.connected = False
        self.owners.unregister(self)
        self.net_health.stop()
        self.alarm.stop()
        if self.client is not None:
            await self.client.close()

    # Events

    @callback
    def _on_event(self, event: dict[str, Any], seq: int) -> None:
        self.seq = max(self.seq, seq)
        for cb in list(self._topic_listeners):
            try:
                cb(event)
            except Exception:
                _LOGGER.exception("Error in a listener of hub event %s", event.get("topic"))
        topic = event.get("topic")
        if topic in ("device_added", "device_removed"):
            self.net_health.on_event(event)
        if topic == "snapshot":
            self._snapshot_seq = seq
            self._apply_snapshot(event)
            self._snapshot.set()
        elif topic == "device_network":
            self._device_network(event, seq)
        elif topic == "device_limit":
            # Admitted, but the hub is full: it does not take the device.
            self.owners.not_joined(self, str(event.get("device")))
        elif topic in ("device_added", "device_updated"):
            dev = event.get("device")
            if isinstance(dev, dict) and dev.get("id"):
                if topic == "device_added":
                    # Paired again after HA's Delete device. (A removal that
                    # waits for the device updates its record meanwhile.)
                    self._ha_removed.discard(dev["id"])
                self.devices[dev["id"]] = dev
                self.owners.evaluate(dev["id"])
                self._sync_device(dev)
                # State messages carry the device's availability too; the hub
                # need not resend them when only the device record changed.
                available = dev.get("available") is not False
                for uid, rec in self.entities.items():
                    if rec.get("device") == dev["id"] and uid in self.states:
                        self.states[uid] = {
                            **self.states[uid],
                            "available": available and not rec.get("orphaned"),
                        }
                self._notify_device(dev["id"])
                self._notify(f"{dev['id']}:ota")
        elif topic == "device_removed":
            self._remove_device(str(event.get("id")))
        elif topic in ("entity_added", "entity_updated"):
            ent = event.get("entity")
            if isinstance(ent, dict) and ent.get("uid"):
                self.entities[ent["uid"]] = ent
                self._create_entities([ent])
                self._notify(ent["uid"])
        elif topic == "entity_removed":
            self._remove_entity(str(event.get("uid")))
        elif topic == "entity_state":
            uid = event.get("uid")
            if isinstance(uid, str):
                self.states[uid] = event
                self._notify(uid)
        elif topic == "permit_join":
            self._set_permit_join(event.get("remaining_s"))
            self._notify_hub()
        elif topic == "health":
            self.net_health.on_event(event)
        elif topic == "alarm_panel":
            self.alarm.on_event(event)
        elif topic == "network_state":
            self.network["state"] = event.get("state")
            self._notify_hub()
        elif topic == "hub_updated":
            # hub/info fields that changed (API 1.4), e.g. `maintenance` once the
            # NCP session is up: the entities that need them are added.
            self.info.update({k: v for k, v in event.items() if k != "topic"})
            self._notify_hub()
            if "ncp_fw" in event or "ncp_product" in event:
                # Another radio firmware: the facts under `ncp` are the old one's.
                self.entry.async_create_background_task(
                    self.hass, self.async_refresh_network(), f"{DOMAIN} network/info"
                )
        elif topic == "network_updated":
            # Channel, TX power, a restore: network/info has the new facts.
            self.entry.async_create_background_task(
                self.hass, self.async_refresh_network(), f"{DOMAIN} network/info"
            )
        elif topic in ("job_done", "job_failed"):
            self.topology.job_finished(event)
        elif topic == "ota_device":
            rec = event.get("device")
            if isinstance(rec, dict) and rec.get("device"):
                self.ota[rec["device"]] = rec
                if (rec.get("job") or {}).get("image") in self.ota_streams.sessions:
                    self.entry.async_create_background_task(
                        self.hass, self.ota_streams.finished(rec), f"{DOMAIN} OTA stream end"
                    )
                self._create_updates()
                self._notify(f"{rec['device']}:ota")
        elif topic == "entity_event":
            uid = event.get("uid")
            for cb in list(self._event_listeners.get(uid, [])):
                cb(event)
        elif topic in ("automation_added", "automation_updated"):
            rule = event.get("automation")
            if isinstance(rule, dict) and isinstance(rule.get("id"), str):
                self.automations[rule["id"]] = rule
                self._create_automation_entities([rule["id"]])
                self._notify(automation_key(rule["id"]))
        elif topic == "automation_removed":
            self._remove_automation(str(event.get("automation")))
        elif topic == "automation_run":
            rule = self.automations.get(str(event.get("automation")))
            if rule is not None:
                rule["last_result"] = event.get("result")
                rule["last_run"] = event.get("time")
                self._notify(automation_key(rule["id"]))
        self.monitor.on_event(event)

    @callback
    def _device_network(self, event: dict[str, Any], seq: int) -> None:
        """A device the hub admitted (API 1.4): it is on this hub's network now.

        Only news: not what the snapshot already covers (`seq`) nor an event
        that comes twice, however often the hub is connected to.
        """
        device_id = event.get("device")
        if (
            event.get("event") not in ("joined", "rejoined")
            or event.get("decision") != "admitted"
            or not isinstance(device_id, str)
            or not self._snapshot.is_set()
            or seq <= self._snapshot_seq
        ):
            return
        join = (event["event"], event.get("time"), event.get("nwk"))
        if self._joins.get(device_id) == join:
            return
        self._joins[device_id] = join
        self.owners.joined(self, device_id)

    @callback
    def watch_green_power(self) -> None:
        """Follow the hub's Green Power pairings (only with several hubs, once per connection)."""
        if self.client is None or self._gp_client is self.client:
            return
        self._gp_client = self.client
        self._gp_open = False
        self.entry.async_create_background_task(
            self.hass, self._async_watch_gp(self.client), f"{DOMAIN} Green Power topic"
        )

    async def _async_watch_gp(self, client: HubClient) -> None:
        try:
            await client.subscribe(["gp"], self._on_gp_event)
        except HubError as err:
            _LOGGER.debug("No Green Power events from %s: %s", self.url, err)

    @callback
    def _on_gp_event(self, event: dict[str, Any], seq: int) -> None:
        """A Green Power device paired: `gp/commissioned` while the pairing window is open.

        Hubs send it too when they hear a device that only their radio knows.
        """
        topic = event.get("topic")
        if topic == "snapshot":
            self._gp_seq = seq
            self._gp_open = (event.get("gp_commissioning") or {}).get("open") is True
        elif seq <= self._gp_seq:
            return
        elif topic == "gp/commissioning":
            self._gp_open = event.get("open") is True
        elif topic == "gp/commissioned" and self._gp_open:
            device_id = (event.get("device") or {}).get("id")
            if isinstance(device_id, str):
                self.owners.joined(self, device_id)

    @callback
    def _apply_snapshot(self, snap: dict[str, Any]) -> None:
        devices = {
            d["id"]: d for d in snap.get("devices") or [] if isinstance(d, dict) and d.get("id")
        }
        entities = {
            e["uid"]: e for e in snap.get("entities") or [] if isinstance(e, dict) and e.get("uid")
        }
        states = {
            s["uid"]: s for s in snap.get("states") or [] if isinstance(s, dict) and s.get("uid")
        }
        self.devices = devices
        # The hub keeps orphans (fingerprint changed) in the snapshot with
        # `orphaned: true`; an entity of a listed device that is missing was
        # removed (a definition changed) while HA was not listening.
        reg = er.async_get(self.hass)
        for ent in er.async_entries_for_config_entry(reg, self.entry.entry_id):
            # A group's may have the config entry's ID in front (`owners.unique_id`).
            uid = ent.unique_id.removeprefix(f"{self.entry.entry_id}_")
            dev = devices.get(uid.rsplit(":", 2)[0])
            if uid.count(":") >= 3 and dev is not None and uid not in entities:
                if dev.get("interview") == "in_progress":
                    continue  # its entities are still being found
                self._created.discard(uid)
                self.states.pop(uid, None)
                reg.async_remove(ent.entity_id)
        self.entities = entities
        self.states = states
        if isinstance(net := snap.get("network"), dict):
            self.network = net
            self._set_permit_join(net.get("permit_join_s"))
            if isinstance(t := net.get("time"), (int, float)):
                self._clock_offset = time.time() - t
        self._update_hub_device()
        self.owners.register(self)
        for device_id in self.owners.listed():
            self.owners.evaluate(device_id)
        for dev in devices.values():
            self._sync_device(dev)
        self._create_entities(list(entities.values()))

    # Automations

    async def _load_automations(self, client: HubClient) -> None:
        try:
            result = await client.request("automations/list")
        except HubError as err:
            _LOGGER.debug("automations/list failed: %s", err)
            return
        rules = result.get("rules") if isinstance(result, dict) else None
        if not isinstance(rules, list):
            return
        fresh = {r["id"]: r for r in rules if isinstance(r, dict) and isinstance(r.get("id"), str)}
        for rule_id in set(self.automations) - set(fresh):
            self._remove_automation(rule_id)
        self.automations = fresh
        self._create_automation_entities(list(fresh))
        for rule_id in fresh:
            self._notify(automation_key(rule_id))

    @callback
    def register_automation_platform(self, platform: str, adder: AutomationAdder) -> None:
        """`platform` creates one entity per automation through `adder`."""
        self._automation_adders[platform] = adder
        self._create_automation_entities(list(self.automations))

    @callback
    def _create_automation_entities(self, rule_ids: list[str]) -> None:
        for platform, adder in self._automation_adders.items():
            new = [r for r in rule_ids if (platform, r) not in self._automations_created]
            self._automations_created.update((platform, r) for r in new)
            if new:
                adder(new)

    @callback
    def _remove_automation(self, rule_id: str) -> None:
        self.automations.pop(rule_id, None)
        self._notify(automation_key(rule_id))
        reg = er.async_get(self.hass)
        for platform, suffix in (("switch", ""), ("button", "_run")):
            self._automations_created.discard((platform, rule_id))
            unique_id = f"{self.entry.entry_id}_automation_{rule_id}{suffix}"
            if entity_id := reg.async_get_entity_id(platform, DOMAIN, unique_id):
                reg.async_remove(entity_id)

    async def async_automation(self, request: str, rule_id: str) -> None:
        """`automations/<request>` (enable, disable, run) for one rule."""
        result = await self.async_request(f"automations/{request}", automation=rule_id)
        if request != "run" and isinstance(result, dict) and result.get("id") == rule_id:
            self.automations[rule_id] = result
            self._notify(automation_key(rule_id))

    # Device registry

    def _hub_model(self, ncp: dict[str, Any]) -> str:
        """The hub's and the radio's versions: all HA's integration page shows of a device.

        `Hub 0.7.8 · Z-Stack ZNP 20240710`. A hub that starts does not know its
        radio yet: the last one known stays, from the device registry after a
        restart of Home Assistant.
        """
        if self._stack is None:
            dev = find_device(dr.async_get(self.hass), self.hub_identifier, self.entry.entry_id)
            model = (dev.model if dev else None) or ""
            self._stack = model.partition(" · ")[2] or None
        stack = stack_label(
            ncp.get("product") or self.info.get("ncp_product"),
            ncp.get("fw") or self.info.get("ncp_fw"),
        )
        if stack and not (self._stack or "").startswith(f"{stack} "):
            self._stack = stack
        version = self.info.get("version")
        if not version and (match := _HUB_NAME.match(str(self.info.get("name") or ""))):
            version = match.group(1)
        parts = (f"Hub {version}" if version else None, self._stack)
        return " · ".join(p for p in parts if p) or "zigbee-rs-hub"

    @callback
    def _update_hub_device(self) -> None:
        ncp = self.network.get("ncp") if isinstance(self.network.get("ncp"), dict) else {}
        hw = " ".join(
            x for x in (ncp.get("board"), f"(NCP {ncp['fw']})" if ncp.get("fw") else None) if x
        )
        self._hub_device_id = (
            dr.async_get(self.hass)
            .async_get_or_create(
                config_entry_id=self.entry.entry_id,
                identifiers={self.hub_identifier},
                manufacturer="zigbee-rs",
                model=self._hub_model(ncp),
                name=self.entry.title,
                sw_version=hub_version(self.info),
                hw_version=hw or None,
                serial_number=self.coordinator_ieee,
                configuration_url=self.url.replace("ws://", "http://", 1).rsplit("/", 1)[0] + "/",
            )
            .id
        )

    @callback
    def _sync_device(self, dev: dict[str, Any]) -> None:
        if not self.owns(dev["id"]):
            self._notify_device_listeners(dev["id"])
            return

        def text(v: Any) -> str | None:
            return None if v is None else str(v)

        via: dict[str, Any] = (
            {"via_device_id": self._hub_device_id}
            if _HAS_VIA_DEVICE_ID
            else {"via_device": self.hub_identifier}
        )
        dr.async_get(self.hass).async_get_or_create(
            config_entry_id=self.entry.entry_id,
            identifiers={(DOMAIN, dev["id"])},
            name=text(dev.get("name")) or dev["id"],
            manufacturer=text(dev.get("manufacturer")),
            model=text(dev.get("model")),
            model_id=text(dev.get("model_id")),
            sw_version=text(dev.get("sw_version")),
            hw_version=text(dev.get("hw_version")),
            serial_number=text(dev.get("ieee") or dev.get("src_id")),
            **via,
        )
        self._notify_device_listeners(dev["id"])

    @callback
    def owns(self, device_id: str) -> bool:
        """Whether the device is this hub's in HA (another one may have it now)."""
        return self.owners.owns(self, device_id)

    @callback
    def device_lost(self, device_id: str) -> None:
        """Another hub has the device now: its entities here are gone."""
        self._created = {u for u in self._created if u.rsplit(":", 2)[0] != device_id}
        self._ota_created.discard(device_id)
        self._notify_device_listeners(device_id)
        self.monitor.owner_changed(device_id)

    @callback
    def device_gained(self, device_id: str) -> None:
        """The device is this hub's now: its entities start here."""
        if (dev := self.devices.get(device_id)) is None:
            return
        self._sync_device(dev)
        self._create_entities([e for e in self.entities.values() if e.get("device") == device_id])
        self._create_updates()
        self.monitor.owner_changed(device_id)

    @callback
    def _remove_device(self, device_id: str) -> None:
        self.devices.pop(device_id, None)
        # Another hub has it or gets it (the device moved here from there):
        # its registry entries stay.
        keep = self.owners.released(self, device_id)
        self._notify_device_listeners(device_id)
        self.ota.pop(device_id, None)
        self._ota_created.discard(device_id)
        for uid in [u for u, e in self.entities.items() if e.get("device") == device_id]:
            self._remove_entity(uid, keep=keep)
        if not keep and device_id not in self._ha_removed:
            self.forget_device(device_id)

    @callback
    def forget_device(self, device_id: str) -> None:
        """The device's entry in HA goes, its entities with it."""
        reg = dr.async_get(self.hass)
        if entry := find_device(reg, (DOMAIN, device_id), self.entry.entry_id):
            if device_id.startswith(GROUP_DEVICES) and len(device_entry_ids(entry)) > 1:
                # Before HA 2026.8 two hubs' groups share it: the other's stays.
                reg.async_update_device(entry.id, remove_config_entry_id=self.entry.entry_id)
            else:
                reg.async_remove_device(entry.id)

    @callback
    def device_gone(self, device_id: str) -> None:
        """The hub removed the device: it goes from HA too (once)."""
        if device_id in self.devices:
            self._remove_device(device_id)

    @callback
    def removed_while_away(self, device_id: str) -> None:
        """A device whose removal waited is missing from a reconnect's snapshot.

        The hub removed it while HA was not connected: it goes from HA too
        (its entities with it; created again if it is paired again).
        """
        if device_id in self.devices:
            return
        self._ha_removed.discard(device_id)
        self._created = {u for u in self._created if u.rsplit(":", 2)[0] != device_id}
        self._remove_device(device_id)

    @callback
    def _remove_entity(self, uid: str, keep: bool = False) -> None:
        rec = self.entities.pop(uid, None)
        self.states.pop(uid, None)
        self._created.discard(uid)
        self._notify(uid)
        if rec is None or keep or self.owners.listed_elsewhere(self, str(rec.get("device"))):
            # Its device is going to the hub that lists it too; an entity that
            # is really gone goes with the next snapshot.
            return
        reg = er.async_get(self.hass)
        platform = rec.get("platform")
        if (
            platform
            and (unique_id := self.owners.unique_id(self, platform, uid))
            and (entity_id := reg.async_get_entity_id(platform, DOMAIN, unique_id))
            and (ent := reg.async_get(entity_id)) is not None
            and ent.config_entry_id == self.entry.entry_id
        ):
            reg.async_remove(entity_id)

    # Entities

    @callback
    def register_platform(self, platform: str, adder: PlatformAdder) -> None:
        """Platform `platform` creates entities through `adder`."""
        self._adders[platform] = adder
        self._create_entities(list(self.entities.values()))

    @callback
    def _create_entities(self, records: list[dict[str, Any]]) -> None:
        by_platform: dict[str, list[dict[str, Any]]] = {}
        for rec in records:
            uid = rec["uid"]
            platform = rec.get("platform")
            if uid in self._created or platform not in self._adders:
                continue
            if rec.get("device") not in self.devices or not self.owns(rec["device"]):
                continue
            self._created.add(uid)
            by_platform.setdefault(platform, []).append(rec)
        for platform, recs in by_platform.items():
            self._adders[platform](recs)

    # OTA

    @callback
    def _on_message(self, msg: dict[str, Any]) -> None:
        if msg.get("type") == "ota/block_needed":
            self.ota_streams.block_needed(msg)
        elif msg.get("type") == "job_result":
            self.topology.job_result(msg)

    async def _async_load_ota(self) -> None:
        """The OTA records of all devices (`ota/devices/list`)."""
        if self.client is None:
            return
        try:
            recs = await self.client.request("ota/devices/list")
            status = await self.client.request("ota/status")
        except HubError as err:
            _LOGGER.debug("ota/devices/list failed: %s", err)
            return
        if isinstance(status, dict) and isinstance(status.get("settings"), dict):
            self.ota_settings = status["settings"]
        self.ota = {
            r["device"]: r
            for r in recs or []
            if isinstance(r, dict) and isinstance(r.get("device"), str)
        }
        self._create_updates()

    async def async_refresh_ota_index(self, force: bool = False) -> None:
        """Fetch the hub's OTA image index (at most daily unless `force`)."""
        if await self.ota_index.refresh(self.ota_settings.get("index_url"), force):
            for device_id in list(self.ota):
                self._notify(f"{device_id}:ota")

    @callback
    def register_update_platform(self, adder: Callable[[list[str]], None]) -> None:
        """The update platform creates one entity per OTA device through `adder`."""
        self._ota_adder = adder
        self._create_updates()

    @callback
    def _create_updates(self) -> None:
        if self._ota_adder is None:
            return
        new = [
            d for d in self.ota if d not in self._ota_created and d in self.devices and self.owns(d)
        ]
        if new:
            self._ota_created.update(new)
            self._ota_adder(new)

    @callback
    def add_listener(self, uid: str, cb: Listener) -> Callable[[], None]:
        """`cb` runs when the entity's record, state or availability changes."""
        self._listeners.setdefault(uid, []).append(cb)
        return lambda: self._listeners.get(uid, []).remove(cb)

    @callback
    def add_event_listener(self, uid: str, cb: EventListener) -> Callable[[], None]:
        """`cb` gets the `entity_event`s of an event entity."""
        self._event_listeners.setdefault(uid, []).append(cb)
        return lambda: self._event_listeners.get(uid, []).remove(cb)

    @callback
    def add_device_listener(self, cb: Callable[[str], None]) -> Callable[[], None]:
        """`cb(device_id)` runs when a device record arrives, changes or is removed."""
        self._device_listeners.append(cb)
        return lambda: self._device_listeners.remove(cb)

    @callback
    def _notify_device_listeners(self, device_id: str) -> None:
        for cb in list(self._device_listeners):
            cb(device_id)

    @callback
    def add_topic_listener(self, cb: EventListener) -> Callable[[], None]:
        """`cb` gets every event of the hub's subscription, the snapshot too."""
        self._topic_listeners.append(cb)
        return lambda: self._topic_listeners.remove(cb)

    @callback
    def add_hub_listener(self, cb: Listener) -> Callable[[], None]:
        """`cb` runs when the connection state changes."""
        self._hub_listeners.append(cb)
        return lambda: self._hub_listeners.remove(cb)

    @callback
    def _notify(self, uid: str) -> None:
        for cb in list(self._listeners.get(uid, [])):
            cb()

    @callback
    def _notify_device(self, device_id: str) -> None:
        for uid, rec in self.entities.items():
            if rec.get("device") == device_id:
                self._notify(uid)

    @callback
    def _notify_hub(self) -> None:
        for cb in list(self._hub_listeners):
            cb()

    @callback
    def notify_hub(self) -> None:
        """The hub listeners run: hub/info changed (its `maintenance`)."""
        self._notify_hub()

    @callback
    def _notify_all(self) -> None:
        for uid in list(self._listeners):
            self._notify(uid)
        self._notify_hub()

    @callback
    def _set_permit_join(self, remaining: Any) -> None:
        if isinstance(remaining, (int, float)) and remaining > 0:
            self.network["permit_join_s"] = remaining
            self.permit_join_until = datetime.now(UTC) + timedelta(seconds=remaining)
        else:
            self.network["permit_join_s"] = 0
            self.permit_join_until = None

    def hub_time(self, value: Any) -> datetime | None:
        """A hub timestamp (s) as a datetime, also before the hub's clock is set."""
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return None
        if value < _EPOCH_FLOOR:
            if self._clock_offset is None:
                return None
            value += self._clock_offset
        return datetime.fromtimestamp(value, UTC)

    def entity_available(self, uid: str) -> bool:
        """Connected, the device is available and the entity is not orphaned."""
        rec = self.entities.get(uid)
        if not self.connected or rec is None or rec.get("orphaned"):
            return False
        dev = self.devices.get(rec.get("device", ""))
        if dev is None or dev.get("available") is False:
            return False
        state = self.states.get(uid)
        return state is None or state.get("available", True) is not False

    # Requests

    async def async_request(
        self, req_type: str, timeout: float | None = None, **params: Any
    ) -> Any:
        """A request; hub errors become `HomeAssistantError`."""
        if self.client is None or not self.connected:
            raise HomeAssistantError(f"zigbee-rs hub at {self.url} is not connected")
        try:
            if timeout is None:
                return await self.client.request(req_type, **params)
            return await self.client.request(req_type, timeout=timeout, **params)
        except HubApiError as err:
            if (asked := link_keys.refusal(err)) is not None:
                raise asked from err
            raise HomeAssistantError(f"{req_type} failed: {err}") from err
        except HubError as err:
            raise HomeAssistantError(f"{req_type} failed: {err}") from err

    async def async_command(
        self, uid: str, command: str, params: dict[str, Any] | None = None
    ) -> Any:
        """`entities/command` with HA's service and parameter names."""
        return await self.async_request(
            "entities/command",
            timeout=COMMAND_TIMEOUT,
            uid=uid,
            command=command,
            params=params or {},
        )

    async def async_sync_time_zone(self) -> None:
        """Give the hub Home Assistant's time zone (option `sync_time_zone`).

        Its IANA name and the POSIX TZ string of its TZif file, when the
        hub's differ. Hubs without `hub/time` are left alone.
        """
        if not self.entry.options.get(CONF_SYNC_TIME_ZONE) or self.client is None:
            return
        name = self.hass.config.time_zone
        if not zone_name(name):
            return
        tz = await self.hass.async_add_executor_job(posix_tz, name)
        if tz is None:
            _LOGGER.warning("No POSIX TZ string for the time zone %s: the hub keeps its own", name)
            return
        try:
            now = await self.client.request("hub/time")
            if not isinstance(now, dict):
                return
            # Hubs before `tz_name` compare by the string only.
            if now.get("tz") == tz and now.get("tz_name", name) == name:
                return
            await self.client.request("hub/time/set", tz=tz, tz_name=name)
        except HubApiError as err:
            if err.code not in ("invalid_format", "unsupported"):
                _LOGGER.warning("Could not set the hub's time zone to %s (%s): %s", name, tz, err)
            return
        except HubError as err:
            _LOGGER.debug("Time zone sync with %s failed: %s", self.url, err)
            return
        _LOGGER.info("The hub's time zone is now %s (%s)", name, tz)

    async def async_permit_join(
        self,
        duration: int,
        include_gp: bool = False,
        target: str | None = None,
        install_code_only: bool = False,
        confirm_unsaved: bool = False,
    ) -> None:
        """Open (or close, duration 0) the network for joining.

        `install_code_only`: only devices with an install code the hub holds
        may join (API 1.10, maintenance feature `install_code_only`).
        `confirm_unsaved`: open it although the hub could not open its store
        (API 1.10: it runs from RAM; refused with `store_unavailable` else).
        """
        params: dict[str, Any] = {"duration_s": duration, "include_gp": include_gp}
        if target:
            params["target"] = target
        if install_code_only:
            params["install_code_only"] = True
        if confirm_unsaved:
            params["confirm_unsaved"] = True
        try:
            await self.async_request("network/permit_join", **params)
        except HomeAssistantError as err:
            cause = err.__cause__
            if isinstance(cause, HubApiError) and cause.code == "store_unavailable":
                why = (self.monitor.store or {}).get("error") or cause.message or cause.code
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="store_unavailable",
                    translation_placeholders={"hub": self.display_name, "error": str(why)},
                ) from err
            raise
        if not self.supports_network:
            return
        # Hubs need not send a `permit_join` event for a window the host
        # opened: assume the requested one (whole network only), then take
        # the hub's own count from network/info. Later events still win.
        if not target:
            self._set_permit_join(duration)
            self._notify_hub()
        await self.async_refresh_network()

    async def _probe_firmware(self, client: HubClient) -> None:
        """`firmware_api`: a hub without `maintenance` in hub/info answers `firmware/status`.

        Hub 0.6.0 lists its maintenance features (`firmware` among them) only once its NCP
        session is up, but serves `firmware/*` from the start (when it has an updater).
        """
        self.firmware_api = False
        if isinstance(self.info.get("maintenance"), list):
            return
        try:
            status = await client.request("firmware/status")
        except HubError as err:
            _LOGGER.debug("firmware/status of %s: %s", self.url, err)
            return
        self.firmware_api = isinstance(status, dict)

    async def async_refresh_network(self) -> None:
        """Reconcile the network facts with network/info (API 1.1)."""
        if self.client is None or not self.connected:
            return
        try:
            net = await self.client.request("network/info")
        except HubError as err:
            _LOGGER.debug("network/info failed: %s", err)
            return
        if not isinstance(net, dict):
            return
        self.network.update(net)
        if "permit_join_s" in net:
            self._set_permit_join(net.get("permit_join_s"))
        self.monitor.network_read()
        if self.connected:
            self._update_hub_device()
        self._notify_hub()

    async def _async_devices_remove(self, device_id: str, **params: Any) -> dict[str, Any]:
        """`devices/remove`: `{"status": "removed" | "removing" | "cancelled"}`.

        API 1.6 answers `removing` (with `deadline`) while the removal waits
        for a sleeping device, and the error `remove_failed` (`HubApiError`)
        when the device did not leave; older hubs answer `null` (removed).
        A device gone from the hub by the time the answer is read is
        `removed`, whatever the answer. The monitor shows what it says.
        """
        if self.client is None or not self.connected:
            raise HomeAssistantError(f"zigbee-rs hub at {self.url} is not connected")
        self.monitor.removal_requested(device_id)
        try:
            result = await self.client.request(
                "devices/remove", timeout=COMMAND_TIMEOUT, device=device_id, **params
            )
        except HubApiError as err:
            if device_id in self.devices:
                self.monitor.removal_answered(device_id, None, err)
                raise
            result = None
        except HubError as err:
            self.monitor.removal_answered(device_id, None, err)
            raise HomeAssistantError(f"devices/remove failed: {err}") from err
        answer = result if isinstance(result, dict) and result.get("status") else None
        if answer is None or device_id not in self.devices:
            # Gone from the hub whatever the answer said: the device confirmed
            # while the answer was on its way, and its `device_removal` and
            # `device_removed` were read before the request resumed.
            answer = {"status": "removed"}
        self.monitor.removal_answered(device_id, answer)
        return answer

    def _removal_error(self, device_id: str, err: HubApiError) -> HomeAssistantError:
        if err.code == "remove_failed":
            return RemovalIncomplete(
                translation_domain=DOMAIN,
                translation_key="removal_failed",
                translation_placeholders={
                    "name": self.monitor.removal_name(device_id),
                    "message": err.message or err.code,
                },
            )
        return HomeAssistantError(f"devices/remove failed: {err}")

    async def async_remove_device(self, device_id: str) -> None:
        """HA's "Delete device": remove it from the network and the hub.

        Returns once it is removed (HA removes its entry). On API 1.6 hubs a
        sleeping device's removal waits until it wakes up and a device that
        does not leave stays: `RemovalIncomplete`, and a repair issue shows
        it until the device is removed (then it goes from HA too).
        """
        self._ha_removed.add(device_id)
        name = self.monitor.removal_name(device_id)
        try:
            answer = await self._async_devices_remove(device_id)
        except HubApiError as err:
            self._ha_removed.discard(device_id)
            raise self._removal_error(device_id, err) from err
        except HomeAssistantError:
            self._ha_removed.discard(device_id)
            raise
        if answer["status"] == "removing":
            self._ha_removed.discard(device_id)
            raise RemovalIncomplete(
                translation_domain=DOMAIN,
                translation_key="removal_pending",
                translation_placeholders={
                    "name": self.monitor.removal_name(device_id),
                    "deadline": self.monitor.removal_deadline(answer.get("deadline")),
                },
            )
        self._remove_device(device_id)
        await self.async_check_removed(device_id, name)

    async def async_check_removed(self, device_id: str, name: str | None = None) -> None:
        """Raise when another hub has the device in HA by now.

        Its removal here is done, but HA would delete the other hub's device.
        """
        if (other := await self.owners.async_owner_name(self, device_id)) is not None:
            raise ListedElsewhere(
                translation_domain=DOMAIN,
                translation_key="removed_listed_elsewhere",
                translation_placeholders={
                    "name": name or self.owners.device_name(device_id),
                    "hub": self.display_name,
                    "other": other,
                },
            )
        if (others := self.owners.undecided(self, device_id)) is not None:
            raise ListedElsewhere(
                translation_domain=DOMAIN,
                translation_key="removed_undecided",
                translation_placeholders={
                    "name": name or self.owners.device_name(device_id),
                    "hub": self.display_name,
                    "others": others,
                },
            )

    async def async_remove_request(
        self, device_id: str, *, force: bool = False, cancel: bool = False
    ) -> dict[str, Any]:
        """`devices/remove` for the service and the repair flows.

        `force`: the hub forgets the device at once; `cancel` (API 1.6): a
        removal that waits or failed ends, the device stays. A removed device
        goes from HA too.
        """
        params: dict[str, Any] = {}
        if force:
            params["force"] = True
        if cancel:
            params["cancel"] = True
        try:
            answer = await self._async_devices_remove(device_id, **params)
        except HubApiError as err:
            raise self._removal_error(device_id, err) from err
        if answer["status"] == "removed":
            self.device_gone(device_id)
            if (other := await self.owners.async_owner_name(self, device_id)) is not None:
                answer["listed_by"] = other
            elif (others := self.owners.undecided(self, device_id)) is not None:
                answer["listed_by"] = others
        return answer

    async def async_device_diagnostics(self, device_id: str) -> Any:
        """`devices/diagnostics`, `None` when unavailable."""
        with contextlib.suppress(HomeAssistantError):
            return await self.async_request("devices/diagnostics", device=device_id)
        return None
