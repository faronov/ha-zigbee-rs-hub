"""The hub's alarm panel: the IAS ACE server keypads talk to (hub API 1.16).

One panel per hub (zigbee-rs-hub device-support 5.4), off until a code is
set and it is enabled (`alarm/config`). `alarm/get` reads it on every
connection, the `alarm_panel` events (topic `network`) follow it; nothing
is polled. Hubs before API 1.16 are not asked; a build without the panel
(zrh-gw03) answers `unsupported`: no panel then, and no error. Any other
failure of `alarm/get` leaves the panel unknown (its entity unavailable,
kept) and asks again, less often each time, while the connection lasts.
A response is dropped when an `alarm_panel` event arrived after its
request was sent: the event is as new or newer.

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

from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .api import API_ALARM, HubApiError, HubClient, HubError, api_has
from .const import DOMAIN, REQUEST_TIMEOUT

_LOGGER = logging.getLogger(__name__)

# The hub's answers when it has no panel: a build without it (`unsupported`)
# or a hub that does not know the request (`invalid_format`).
ABSENT = ("unsupported", "invalid_format")
# States with a delay running (`seconds_remaining`).
DELAYS = ("arming", "pending")
# States arming is refused in, as for a keypad (not ready, Arm Response 0x05).
NOT_READY = ("pending", "triggered")
# How long `alarm/get` waits, and how soon a failed one is asked again
# (doubling up to the most).
READ_TIMEOUT = REQUEST_TIMEOUT
RETRY_MIN = 5.0
RETRY_MAX = 300.0


class AlarmPanel:
    """The last known state and settings of one hub's alarm panel.

    Three cases: known (`alarm/get` answered on this connection, or an
    `alarm_panel` event came), absent (the hub has no panel: before API
    1.16, or it answered `unsupported`) and unknown (not read yet, or the
    read failed: the last record is kept but not shown as current).
    """

    def __init__(self, hub: Any) -> None:
        """Panel of `hub` (a `ZigbeeRsHub`)."""
        self.hub = hub
        # The hub's record (never with the code); None before the first one.
        self.record: dict[str, Any] | None = None
        # The record is the hub's current one (read or announced since connecting).
        self.known = False
        # The hub has no panel (a definite answer).
        self.absent = False
        # When the delay running at the last record ends.
        self.delay_ends: datetime | None = None
        # `alarm_panel` events so far: a response whose request went out
        # before the last one is older than it.
        self.events = 0
        self._retry: CALLBACK_TYPE | None = None
        self._retry_delay = RETRY_MIN
        self._listeners: list[Callable[[], None]] = []

    @property
    def supported(self) -> bool:
        """The hub has the panel and its record is current."""
        return self.known and not self.absent and self.record is not None

    @property
    def enabled(self) -> bool:
        """The panel answers keypads (it has a code and is enabled), as the hub says now."""
        return self.supported and self.record is not None and self.record.get("enabled") is True

    @property
    def gone(self) -> bool:
        """Definitely no panel to show: the hub has none, or it says it is disabled."""
        return self.absent or (self.supported and not self.enabled)

    @property
    def not_ready(self) -> bool:
        """In alarm or its entry delay: arming is refused there (a keypad's 0x05)."""
        return self.enabled and (self.record or {}).get("state") in NOT_READY

    @callback
    def add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        """`cb` runs when the panel's record or what is known of it changes."""
        self._listeners.append(cb)
        return lambda: self._listeners.remove(cb)

    @callback
    def _set(self, record: Any) -> None:
        if not isinstance(record, dict) or not isinstance(record.get("state"), str):
            return
        self.record = {k: v for k, v in record.items() if k not in ("topic", "code")}
        self.known = True
        self.absent = False
        self._retry_delay = RETRY_MIN
        seconds = record.get("seconds_remaining")
        self.delay_ends = (
            dt_util.utcnow() + timedelta(seconds=seconds)
            if record["state"] in DELAYS and isinstance(seconds, int) and seconds > 0
            else None
        )
        self._notify()

    @callback
    def _set_answer(self, record: Any, events: int) -> None:
        """A response to a request sent when `events` events had come."""
        if self.events != events:
            # An event came after the request went out: it is as new or newer.
            return
        self._set(record)

    @callback
    def _notify(self) -> None:
        for cb in list(self._listeners):
            cb()

    async def async_connected(self, client: HubClient) -> None:
        """Read the panel on (re)connect, from hubs of API 1.16 on."""
        self.stop()
        self._retry_delay = RETRY_MIN
        if not api_has(self.hub.info.get("api_version"), API_ALARM):
            self._absent()
            return
        if self.known:
            # Until it is read again: what changed while away is not known.
            self.known = False
            self._notify()
        await self._read(client)

    async def _read(self, client: HubClient) -> None:
        events = self.events
        try:
            record = await client.request("alarm/get", timeout=READ_TIMEOUT)
        except HubApiError as err:
            if err.code in ABSENT:
                self._absent()
            else:
                self._failed(client, err)
            return
        except HubError as err:
            self._failed(client, err)
            return
        self._set_answer(record, events)

    @callback
    def _failed(self, client: HubClient, err: HubError) -> None:
        """Unknown until a read succeeds: asked again while this connection lasts."""
        delay = self._retry_delay
        self._retry_delay = min(delay * 2, RETRY_MAX)
        _LOGGER.debug("alarm/get of %s: %s; again in %.0f s", self.hub.url, err, delay)

        @callback
        def again(_now: Any) -> None:
            self._retry = None
            if (
                self.known
                or self.hub.stopping
                or client is not self.hub.client
                or client.closed.is_set()
            ):
                return
            self.hub.entry.async_create_background_task(
                self.hub.hass, self._read(client), f"{DOMAIN} alarm/get"
            )

        self.stop()
        self._retry = async_call_later(self.hub.hass, delay, again)

    @callback
    def stop(self) -> None:
        """No read is scheduled any more."""
        if self._retry is not None:
            self._retry()
            self._retry = None

    @callback
    def _absent(self) -> None:
        changed = not self.absent or self.record is not None
        self.record = None
        self.known = True
        self.absent = True
        self.delay_ends = None
        if changed:
            self._notify()

    @callback
    def on_event(self, event: dict[str, Any]) -> None:
        """An `alarm_panel` event: the panel's state or settings changed."""
        self.events += 1
        self._set(event)

    async def async_set(self, state: str, code: str | None) -> None:
        """`alarm/set`: the hub checks a code that is given (a wrong one changes nothing)."""
        params: dict[str, Any] = {"state": state}
        if code:
            params["code"] = code
        events = self.events
        try:
            record = await self.hub.async_request("alarm/set", **params)
        except HomeAssistantError as err:
            cause = err.__cause__
            if isinstance(cause, HubApiError) and cause.code == "invalid_code":
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="alarm_invalid_code"
                ) from err
            if isinstance(cause, HubApiError) and cause.code == "invalid_state":
                if "not ready" in cause.message:
                    # Hubs after 0.7.3: an armed state in alarm or its entry delay.
                    raise ServiceValidationError(
                        translation_domain=DOMAIN, translation_key="alarm_not_ready"
                    ) from err
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="alarm_not_enabled",
                    translation_placeholders={"hub": self.hub.display_name},
                ) from err
            raise
        self._set_answer(record, events)

    async def async_config(self, **fields: Any) -> None:
        """`alarm/config`: what is given changes (`code` None removes it and disables the panel)."""
        events = self.events
        self._set_answer(await self.hub.async_request("alarm/config", **fields), events)

    def as_dict(self) -> dict[str, Any] | None:
        """For the diagnostics (the hub's record has no code)."""
        return self.record
