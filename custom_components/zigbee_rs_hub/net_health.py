"""The hub's network health (`network/health`, hub API 1.11).

The hub keeps each device's link over the last hours and a score of the
network (docs/network-health.md); this keeps the last answer for the
hub-level score sensor and the per-device weak-link binary sensors. It is
read on connect, every ten minutes while any of them is enabled and
shortly after a device joins or goes; the `health` events (topic
`network`) update a device's flag or the score at once.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
import logging
from typing import Any

from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.helpers.event import async_call_later, async_track_time_interval

from .api import HubClient, HubError
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

FEATURE = "health"
REFRESH_INTERVAL = timedelta(minutes=10)
# Pages read at most (a full table of 256 devices takes two).
MAX_PAGES = 8
# A device joined or went: read again this much later (once for a burst).
REFRESH_SOON = 10.0


class NetworkHealth:
    """The last `network/health` of one hub."""

    def __init__(self, hub: Any) -> None:
        """Health of `hub` (a `ZigbeeRsHub`)."""
        self.hub = hub
        self.summary: dict[str, Any] | None = None
        self.devices: dict[str, dict[str, Any]] = {}
        self._listeners: list[Callable[[], None]] = []
        self._soon: CALLBACK_TYPE | None = None
        self._poll: CALLBACK_TYPE | None = None

    @property
    def supported(self) -> bool:
        """The hub keeps the network's health (`health` in hub/info `maintenance`)."""
        return FEATURE in (self.hub.info.get("maintenance") or [])

    @callback
    def add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        """`cb` runs when the health changes.

        While any listens (an entity is enabled), the health is read every
        ten minutes.
        """
        self._listeners.append(cb)
        if self._poll is None:
            self._poll = async_track_time_interval(self.hub.hass, self._interval, REFRESH_INTERVAL)

        @callback
        def remove() -> None:
            self._listeners.remove(cb)
            if not self._listeners:
                self._stop_poll()

        return remove

    async def _interval(self, _now: Any) -> None:
        await self.async_refresh()

    @callback
    def _stop_poll(self) -> None:
        if self._poll is not None:
            self._poll()
            self._poll = None

    @callback
    def _notify(self) -> None:
        for cb in list(self._listeners):
            cb()

    async def async_connected(self, client: HubClient) -> None:
        """Read it on (re)connect, when the hub has it."""
        if self.supported:
            await self._read(client)

    async def async_refresh(self) -> None:
        """Read it again (every ten minutes, or after a device joined or went)."""
        client = self.hub.client
        if self.supported and client is not None and self.hub.connected:
            await self._read(client)

    async def _read(self, client: HubClient) -> None:
        devices: dict[str, dict[str, Any]] = {}
        summary: dict[str, Any] | None = None
        offset: Any = 0
        try:
            for _ in range(MAX_PAGES):
                page = await client.request("network/health", offset=offset)
                if not isinstance(page, dict):
                    return
                summary = summary or page
                for d in page.get("devices") or []:
                    if isinstance(d, dict) and isinstance(d.get("device"), str):
                        devices[d["device"]] = d
                offset = page.get("next")
                if not isinstance(offset, int):
                    break
        except HubError as err:
            _LOGGER.debug("network/health failed: %s", err)
            return
        if summary is None:
            return
        self.summary = {k: v for k, v in summary.items() if k != "devices"}
        self.devices = devices
        self._notify()

    @callback
    def stop(self) -> None:
        """No read is scheduled any more (the entry unloads)."""
        if self._soon is not None:
            self._soon()
            self._soon = None
        self._stop_poll()

    @callback
    def _refresh_soon(self) -> None:
        if self._soon is not None or not self.supported:
            return

        @callback
        def run(_now: Any) -> None:
            self._soon = None
            if not self.hub.stopping:
                self.hub.entry.async_create_background_task(
                    self.hub.hass, self.async_refresh(), f"{DOMAIN} network health"
                )

        self._soon = async_call_later(self.hub.hass, REFRESH_SOON, run)

    @callback
    def on_event(self, event: dict[str, Any]) -> None:
        """A `health` event (a device's flag changed, or the network's grade), or a device joined or went."""
        topic = event.get("topic")
        if topic in ("device_added", "device_removed"):
            self._refresh_soon()
            return
        if topic != FEATURE:
            return
        dev = event.get("device")
        if isinstance(dev, str):
            rec = self.devices.setdefault(dev, {"device": dev})
            for k in ("weak_link", "reasons", "lqi", "rssi"):
                if k in event:
                    rec[k] = event[k]
        elif self.summary is not None:
            for k in ("score", "grade", "reasons"):
                if k in event:
                    # The event names the reasons' codes only.
                    if k == "reasons":
                        old = {
                            r.get("code"): r
                            for r in self.summary.get("reasons") or []
                            if isinstance(r, dict)
                        }
                        self.summary[k] = [old.get(c) or {"code": c} for c in event[k]]
                    else:
                        self.summary[k] = event[k]
        else:
            return
        self._notify()

    def device(self, device_id: str) -> dict[str, Any] | None:
        """The last health of a hub device."""
        return self.devices.get(device_id)
