"""The hub's alarm panel: the IAS ACE server keypads talk to (hub API 1.16).

One panel per hub (zigbee-rs-hub device-support 5.4), off until a code is
set and it is enabled (`alarm/config`). `alarm/get` reads it on every
connection, the `alarm_panel` events (topic `network`) follow it; nothing
is polled. Hubs before API 1.16 are not asked; a build without the panel
(zrh-gw03) answers `unsupported`: no panel then, and no error.

The hub never returns the panel's code (`code_set` tells whether there is
one), and the integration never keeps it: a code given to arm, disarm or
configure goes to the hub in the request and nowhere else (no state, no
attribute, no log, no config entry).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util

from .api import API_ALARM, HubApiError, HubClient, HubError, api_has
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# The hub's answers when it has no panel: a build without it (`unsupported`)
# or a hub that does not know the request (`invalid_format`).
ABSENT = ("unsupported", "invalid_format")
# States with a delay running (`seconds_remaining`).
DELAYS = ("arming", "pending")


class AlarmPanel:
    """The last known state and settings of one hub's alarm panel."""

    def __init__(self, hub: Any) -> None:
        """Panel of `hub` (a `ZigbeeRsHub`)."""
        self.hub = hub
        # `alarm/get` (never with the code); None: the hub has no panel.
        self.record: dict[str, Any] | None = None
        # When the delay running at the last record ends.
        self.delay_ends: datetime | None = None
        self._listeners: list[Callable[[], None]] = []

    @property
    def supported(self) -> bool:
        """The hub has the panel (API 1.16 and it answered `alarm/get`)."""
        return self.record is not None

    @property
    def enabled(self) -> bool:
        """The panel answers keypads (it has a code and is enabled)."""
        return self.record is not None and self.record.get("enabled") is True

    @callback
    def add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        """`cb` runs when the panel's record changes."""
        self._listeners.append(cb)
        return lambda: self._listeners.remove(cb)

    @callback
    def _set(self, record: Any) -> None:
        if not isinstance(record, dict) or not isinstance(record.get("state"), str):
            return
        self.record = {k: v for k, v in record.items() if k not in ("topic", "code")}
        seconds = record.get("seconds_remaining")
        self.delay_ends = (
            dt_util.utcnow() + timedelta(seconds=seconds)
            if record["state"] in DELAYS and isinstance(seconds, int) and seconds > 0
            else None
        )
        self._notify()

    @callback
    def _notify(self) -> None:
        for cb in list(self._listeners):
            cb()

    async def async_connected(self, client: HubClient) -> None:
        """Read the panel on (re)connect, from hubs of API 1.16 on."""
        if not api_has(self.hub.info.get("api_version"), API_ALARM):
            self._absent()
            return
        try:
            record = await client.request("alarm/get")
        except HubApiError as err:
            if err.code in ABSENT:
                self._absent()
            else:
                _LOGGER.debug("alarm/get of %s: %s", self.hub.url, err)
            return
        except HubError as err:
            _LOGGER.debug("alarm/get of %s: %s", self.hub.url, err)
            return
        self._set(record)

    @callback
    def _absent(self) -> None:
        if self.record is not None:
            self.record = None
            self.delay_ends = None
            self._notify()

    @callback
    def on_event(self, event: dict[str, Any]) -> None:
        """An `alarm_panel` event: the panel's state or settings changed."""
        self._set(event)

    async def async_set(self, state: str, code: str | None) -> None:
        """`alarm/set`: the hub checks a code that is given (a wrong one changes nothing)."""
        params: dict[str, Any] = {"state": state}
        if code:
            params["code"] = code
        try:
            record = await self.hub.async_request("alarm/set", **params)
        except HomeAssistantError as err:
            cause = err.__cause__
            if isinstance(cause, HubApiError) and cause.code == "invalid_code":
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="alarm_invalid_code"
                ) from err
            if isinstance(cause, HubApiError) and cause.code == "invalid_state":
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="alarm_not_enabled",
                    translation_placeholders={"hub": self.hub.display_name},
                ) from err
            raise
        self._set(record)

    async def async_config(self, **fields: Any) -> None:
        """`alarm/config`: what is given changes (`code` None removes it and disables the panel)."""
        self._set(await self.hub.async_request("alarm/config", **fields))

    def as_dict(self) -> dict[str, Any] | None:
        """For the diagnostics (the hub's record has no code)."""
        return self.record
