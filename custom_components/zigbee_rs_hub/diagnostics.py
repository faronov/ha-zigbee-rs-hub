"""Diagnostics: how the hub is doing and its model as the integration sees it, redacted."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
import ipaddress
import re
from typing import Any
from urllib.parse import urlsplit

from homeassistant.components.diagnostics import REDACTED
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceEntry

from . import ZigbeeRsHubConfigEntry
from .const import DOMAIN, TO_REDACT
from .hub import ZigbeeRsHub

# A hub that hangs must not hold up the download.
TIMEOUT = 5.0

# The MQTT broker's credentials (the hub never returns the password).
SECRETS = TO_REDACT | {"username"}
# Who and where the hub is: hidden here, and in every text that repeats the
# value (`wifi.state` "up, ws://192.168.…"). Only texts: `host` is also an
# object with the kernel and the architecture (`hub/system` on Linux).
IDENTITY = {
    "ssid",
    "bssid",
    "ip",
    "ipv6",
    "mac",
    "host",
    "hostname",
    "peer",
    "coordinator_ieee",
    "ext_pan_id",
    "extended_pan_id",
    "backup_epid",
}
# Names a version or a sentence also has.
COMMON_NAMES = {"zigbee-rs-hub", "localhost"}

_LAN_URL = re.compile(r"\b(?:ws|wss|tcp|mqtt|mqtts)://[^\s,;]+")
_HOST = re.compile(r"(\b(?:ws|wss|tcp|mqtt|mqtts)://)(?:\[[^\]\s]*\]|[^/:\s,;]+)")
_MAC = re.compile(r"(?<![0-9a-f:-])(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}(?![0-9a-f:-])", re.I)
_EUI64 = re.compile(r"(EUI-64 )[0-9a-f]{16}\b", re.I)
_HOME = re.compile(r"(/(?:home|Users)/)[^/\s]+")
# Not the four numbers of a radio's version ("EmberZNet 10.1.0.0").
_IPV4 = re.compile(r"(?<!EmberZNet )(?<!stack )(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?![\w.])")
_IPV6 = re.compile(r"(?<![\w:])[0-9a-f]{0,4}(?::[0-9a-f]{0,4}){2,7}(?![\w:])", re.I)


def _host(url: str) -> str | None:
    try:
        return urlsplit(url).hostname
    except ValueError:
        return None


def _identities(data: Any) -> set[str]:
    """The values that name the hub, wherever `data` tells them."""
    found: set[str] = set()
    if isinstance(data, dict):
        for k, v in data.items():
            if k in IDENTITY and isinstance(v, str):
                found.add(v)
            found |= _identities(v)
    elif isinstance(data, list):
        for v in data:
            found |= _identities(v)
    elif isinstance(data, str):
        found |= {h for u in _LAN_URL.findall(data) if (h := _host(u))}
    return found


def _lan_address(m: re.Match[str]) -> str:
    text = m.group(0)
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return text
    if ip.version == 6:  # Not an IEEE address with colons.
        return REDACTED if any(len(g) > 2 for g in text.split(":")) else text
    return REDACTED if ip.is_private and not ip.is_unspecified else text


def _redact(data: Any, names: Iterable[str]) -> Any:
    """`data` without secrets, and without `names` in any text."""
    known = sorted(
        {n for n in names if len(n) >= 4 and n.lower() not in COMMON_NAMES}, key=len, reverse=True
    )
    literal = (
        re.compile(rf"(?<!\w)(?:{'|'.join(re.escape(n) for n in known)})(?!\w)", re.I)
        if known
        else None
    )

    def text(s: str) -> str:
        if literal is not None:
            s = literal.sub(REDACTED, s)
        s = _HOST.sub(rf"\1{REDACTED}", s)
        s = _EUI64.sub(rf"\1{REDACTED}", s)
        s = _HOME.sub(rf"\1{REDACTED}", s)
        s = _MAC.sub(REDACTED, s)
        s = _IPV4.sub(_lan_address, s)
        return _IPV6.sub(_lan_address, s)

    def walk(v: Any, key: Any = None) -> Any:
        if v is None or v == "":
            return v
        if key in SECRETS or (key in IDENTITY and isinstance(v, str)):
            return REDACTED
        if isinstance(v, dict):
            return {text(k) if isinstance(k, str) else k: walk(x, k) for k, x in v.items()}
        if isinstance(v, list | tuple):
            return [walk(x) for x in v]
        return text(v) if isinstance(v, str) else v

    return walk(data)


def _hub_names(hub: ZigbeeRsHub) -> set[str]:
    """The hub's address and the coordinator's IEEE address, which other parts repeat."""
    names = set()
    if (host := _host(hub.url)) and ("." in host or ":" in host):
        names.add(host)
    # The entry's unique ID is the coordinator's, also while the hub is away.
    for ieee in (hub.coordinator_ieee, hub.entry.unique_id):
        if ieee and re.fullmatch(r"[0-9a-f]{16}", ieee, re.I):
            names |= {ieee, ":".join(ieee[i : i + 2] for i in range(0, 16, 2))}
    return names


async def _ask(hub: ZigbeeRsHub, request: str) -> tuple[dict[str, Any] | None, str | None]:
    """The answer, or why there is none."""
    try:
        answer = await hub.async_request(request, timeout=TIMEOUT)
    except HomeAssistantError as err:
        return None, str(err)
    return (answer, None) if isinstance(answer, dict) else (None, "no answer")


async def _hub_status(hub: ZigbeeRsHub) -> dict[str, Any]:
    """How the hub is doing: asked now, else what it said last."""

    async def radio() -> tuple[dict[str, Any] | None, str | None]:
        # The radio's own counters, over its cable: no Zigbee traffic.
        if "diagnostics" not in (hub.info.get("maintenance") or []):
            return None, None
        return await _ask(hub, "network/diagnostics")

    (system, system_error), (counters, counters_error) = await asyncio.gather(
        _ask(hub, "hub/system"), radio()
    )
    # An older reading, for a hub that does not answer now.
    last = None if system is not None else hub.monitor.system
    crashes = hub.crashes
    status = {
        "connected": hub.connected,
        "info": hub.info,
        "system": system,
        "system_error": system_error,
        "system_last_known": last,
        "crashes": {
            "records": [
                {k: v for k, v in r.items() if k != "log"} for r in crashes.records.values()
            ],
            "coredump": crashes.coredump,
        }
        if crashes.supported
        else None,
        # `hub/system` `store` (API 1.10), its state from the last `store` event.
        "store": hub.monitor.store,
        "network": hub.network or None,
        "network_health": hub.net_health.summary,
        "radio": counters,
        "radio_error": counters_error,
    }
    return {k: v for k, v in status.items() if v is not None}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ZigbeeRsHubConfigEntry
) -> dict[str, Any]:
    """Entry diagnostics: the hub's state and everything it lists."""
    hub = entry.runtime_data
    status = await _hub_status(hub)
    names = _hub_names(hub)
    return {
        **_redact(
            {
                "entry": {"data": dict(entry.data), "unique_id": entry.unique_id},
                "url": hub.url,
                "seq": hub.seq,
                "hello": hub.client.hello if hub.client else None,
                "store": None,
                "network_health": None,
                **status,
                "settings": hub.settings.as_dict(),
            },
            names | _identities(status) | _identities(hub.settings.as_dict()),
        ),
        **_redact(
            {
                "devices": list(hub.devices.values()),
                # Listed here too, but another hub has them now.
                "devices_of_other_hubs": [d for d in hub.devices if not hub.owns(d)],
                "entities": list(hub.entities.values()),
                "states": list(hub.states.values()),
                "catalog": hub.catalog.as_dict(),
                "topology": hub.topology.last,
                # `alarm/get` (API 1.16): the hub never sends the panel's code.
                "alarm_panel": hub.alarm.as_dict(),
                "backups": hub.backups.as_dict(),
            },
            names,
        ),
    }


async def async_get_device_diagnostics(
    hass: HomeAssistant, entry: ZigbeeRsHubConfigEntry, device: DeviceEntry
) -> dict[str, Any]:
    """Device diagnostics: the hub's state, or a device's record, entities and frames."""
    hub = entry.runtime_data
    ident = next((i for d, i in device.identifiers if d == DOMAIN and i in hub.devices), None)
    if ident is None:
        status = await _hub_status(hub)
        return {"hub": _redact(status, _hub_names(hub) | _identities(status))}
    return _redact(
        {
            "device": hub.devices[ident],
            "entities": [e for e in hub.entities.values() if e.get("device") == ident],
            "states": [
                hub.states[u]
                for u, e in hub.entities.items()
                if e.get("device") == ident and u in hub.states
            ],
            "hub_diagnostics": await hub.async_device_diagnostics(ident),
        },
        _hub_names(hub),
    )
