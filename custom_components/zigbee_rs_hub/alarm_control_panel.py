"""The hub's alarm panel (IAS ACE, hub API 1.16) as an alarm control panel.

One entity on the hub device while the panel is enabled (alarm.py); none on
hubs before API 1.16, on builds without the panel (zrh-gw03) and while it
is off. Its state follows the hub's `alarm_panel` events.

Codes go as the hub checks them: disarming needs the code (as from a
keypad), arming too when the panel says `arm_requires_code`; the hub
refuses a wrong one. Arming in alarm or its entry delay is refused before
any request, as a keypad's Arm is (hub 0.7.3 would let `alarm/set` cancel
them without the code; later hubs refuse it too). The code is text of 1 to
16 characters, so the entity asks for text, not digits. Trigger goes
through the hub's entry delay (`pending`), as Home Assistant's manual
panel does. Bypassing zones is not offered: the hub's panel does not
support it (every zone answers Not Allowed).
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntity,
    AlarmControlPanelEntityFeature,
    AlarmControlPanelState,
    CodeFormat,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ZigbeeRsHubConfigEntry
from .const import DOMAIN
from .entity import HubEntity
from .hub import ZigbeeRsHub

KEY = "alarm_panel"

STATES: dict[str, AlarmControlPanelState] = {
    "disarmed": AlarmControlPanelState.DISARMED,
    "armed_home": AlarmControlPanelState.ARMED_HOME,
    "armed_night": AlarmControlPanelState.ARMED_NIGHT,
    "armed_away": AlarmControlPanelState.ARMED_AWAY,
    "arming": AlarmControlPanelState.ARMING,
    "pending": AlarmControlPanelState.PENDING,
    "triggered": AlarmControlPanelState.TRIGGERED,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ZigbeeRsHubConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """The panel's entity while the hub's panel is enabled.

    Added when it is enabled (also later, from an `alarm_panel` event or a
    reconnect); removed only when the hub says it is disabled or that it
    has no panel. While the panel is unknown (`alarm/get` failed, it is
    asked again) an entity Home Assistant already has stays, unavailable.
    """
    hub: ZigbeeRsHub = entry.runtime_data
    unique_id = f"{entry.entry_id}_{KEY}"
    added = False

    @callback
    def check() -> None:
        nonlocal added
        reg = er.async_get(hass)
        entity_id = reg.async_get_entity_id("alarm_control_panel", DOMAIN, unique_id)
        if hub.alarm.gone:
            added = False
            if entity_id:
                reg.async_remove(entity_id)
            return
        if not added and (hub.alarm.enabled or entity_id):
            added = True
            async_add_entities([ZigbeeRsAlarmPanel(hub)])

    check()
    entry.async_on_unload(hub.alarm.add_listener(check))


class ZigbeeRsAlarmPanel(HubEntity, AlarmControlPanelEntity):
    """The hub's alarm panel."""

    _attr_supported_features = (
        AlarmControlPanelEntityFeature.ARM_HOME
        | AlarmControlPanelEntityFeature.ARM_AWAY
        | AlarmControlPanelEntityFeature.ARM_NIGHT
        | AlarmControlPanelEntityFeature.TRIGGER
    )

    def __init__(self, hub: ZigbeeRsHub) -> None:
        """Alarm panel of `hub`."""
        super().__init__(hub, KEY)

    @property
    def _record(self) -> dict[str, Any]:
        return self.hub.alarm.record or {}

    @property
    def available(self) -> bool:
        """Connected and the hub said the panel is enabled (since connecting)."""
        return self.hub.connected and self.hub.alarm.enabled

    @property
    def alarm_state(self) -> AlarmControlPanelState | None:
        """The panel's state."""
        return STATES.get(str(self._record.get("state")))

    @property
    def code_format(self) -> CodeFormat | None:
        """Text (1 to 16 characters) once the panel has a code."""
        return CodeFormat.TEXT if self._record.get("code_set") else None

    @property
    def code_arm_required(self) -> bool:
        """Arming needs the code too (`arm_requires_code`)."""
        return self._record.get("arm_requires_code") is True

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Why it is in alarm, its delays and when the running one ends (never the code)."""
        ends = self.hub.alarm.delay_ends
        return {
            "alarm": self._record.get("alarm"),
            "exit_delay": self._record.get("exit_delay_s"),
            "entry_delay": self._record.get("entry_delay_s"),
            "delay_ends": ends.isoformat() if ends else None,
        }

    async def async_added_to_hass(self) -> None:
        """Also follow the panel's events."""
        await super().async_added_to_hass()
        self.async_on_remove(self.hub.alarm.add_listener(self._hub_update))

    async def async_alarm_disarm(self, code: str | None = None) -> None:
        """Disarm: with the code, as from a keypad."""
        if not code and self._record.get("code_set"):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="alarm_code_required"
            )
        await self.hub.alarm.async_set("disarmed", code)

    async def _arm(self, state: str, code: str | None) -> None:
        # Not out of an alarm or its entry delay (a keypad's Arm is refused
        # there; hub 0.7.3's alarm/set would cancel them without the code).
        if self.hub.alarm.not_ready:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="alarm_not_ready"
            )
        await self.hub.alarm.async_set(state, code)

    async def async_alarm_arm_home(self, code: str | None = None) -> None:
        """Arm home (the hub's exit delay first)."""
        await self._arm("armed_home", code)

    async def async_alarm_arm_night(self, code: str | None = None) -> None:
        """Arm night."""
        await self._arm("armed_night", code)

    async def async_alarm_arm_away(self, code: str | None = None) -> None:
        """Arm away."""
        await self._arm("armed_away", code)

    async def async_alarm_trigger(self, code: str | None = None) -> None:
        """In alarm after the hub's entry delay (`pending`), at once without one."""
        await self.hub.alarm.async_set("pending", code)
