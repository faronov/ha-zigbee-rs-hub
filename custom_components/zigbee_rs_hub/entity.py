"""Base entity: one hub entity record (spec 4.2) → one HA entity."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, PRIMARY_KEYS, TRANSLATED_KEYS
from .hub import ZigbeeRsHub, automation_key

# Platforms whose device classes have names in HA's own translations.
_DEVICE_CLASS_NAMED = frozenset({"sensor", "binary_sensor", "number", "button"})
# The hub's device-level diagnostics (endpoint 0) HA enables although the
# hub marks them `enabled_default: false`: link quality and last seen are
# the first thing to look at for a device that stopped working.
ENABLED_DIAGNOSTICS = frozenset({"linkquality", "last_seen"})


def setup_platform(
    entry: ConfigEntry,
    platform: str,
    async_add_entities: AddEntitiesCallback,
    factory: Callable[[ZigbeeRsHub, dict[str, Any]], Entity],
) -> None:
    """Create the platform's entities now and whenever the hub adds some."""
    hub: ZigbeeRsHub = entry.runtime_data

    @callback
    def add(records: list[dict[str, Any]]) -> None:
        async_add_entities([factory(hub, r) for r in records])

    hub.register_platform(platform, add)


def capability(record: dict[str, Any], name: str, default: Any = None) -> Any:
    """A field of the record's `capabilities`."""
    caps = record.get("capabilities") or {}
    value = caps.get(name)
    return default if value is None else value


def enum_or_none(enum: Any, value: Any) -> Any:
    """`enum(value)`, or `None` for values this HA version does not know."""
    if value is None:
        return None
    try:
        return enum(value)
    except ValueError:
        return None


class ZigbeeRsEntity(Entity):
    """An entity of a hub device; state pushed by the hub."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, hub: ZigbeeRsHub, record: dict[str, Any]) -> None:
        """Entity for `record`."""
        self.hub = hub
        self.uid: str = record["uid"]
        self.record = record
        self._attr_unique_id = hub.owners.unique_id(hub, record.get("platform", ""), self.uid)
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, record["device"])})
        enabled = record.get("enabled_default", True) is not False
        if record.get("endpoint") == 0 and record.get("key") in ENABLED_DIAGNOSTICS:
            enabled = True
        self._attr_entity_registry_enabled_default = enabled
        self._attr_entity_category = enum_or_none(EntityCategory, record.get("category"))
        self._set_name(record)
        self._apply_record(record)
        self._apply_state(self.state_msg)

    def _set_name(self, record: dict[str, Any]) -> None:
        # Back to the class defaults first: a renamed record (a definition
        # resolved, a user name) may drop the name for a translation key.
        for attr in ("_attr_name", "_attr_translation_key"):
            self.__dict__.pop(attr, None)
        platform = record.get("platform", "")
        key = record.get("key", "")
        name = record.get("name")
        tkey = record.get("translation_key")
        if name:
            self._attr_name = name[:1].upper() + name[1:]
        elif key in PRIMARY_KEYS:
            self._attr_name = None
        elif (platform, tkey or key) in TRANSLATED_KEYS:
            # Also keys with a device class (`last_seen` is a timestamp).
            self._attr_translation_key = tkey or key
        elif record.get("device_class") and platform in _DEVICE_CLASS_NAMED:
            pass  # HA names it after the device class
        else:
            self._attr_name = (tkey or key).replace("_", " ").capitalize()

    @property
    def state_msg(self) -> dict[str, Any]:
        """The last `entity_state` message (empty before the first one)."""
        return self.hub.states.get(self.uid) or {}

    @property
    def hub_state(self) -> Any:
        """The `state` of the last state message."""
        return self.state_msg.get("state")

    @property
    def hub_attributes(self) -> dict[str, Any]:
        """The `attributes` of the last state message."""
        return self.state_msg.get("attributes") or {}

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """`restored: true` while the value is the one the hub kept over its restart."""
        return {"restored": True} if self.hub_attributes.get("restored") else None

    @property
    def available(self) -> bool:
        """Connected, device available, entity not orphaned."""
        return self.hub.entity_available(self.uid)

    def _apply_record(self, record: dict[str, Any]) -> None:
        """Static data from the entity record (subclasses)."""

    def _apply_state(self, msg: dict[str, Any]) -> None:
        """State from a state message (subclasses)."""

    async def async_added_to_hass(self) -> None:
        """Follow the hub's updates."""
        self.async_on_remove(self.hub.add_listener(self.uid, self._handle_update))

    @callback
    def _handle_update(self) -> None:
        if self.uid not in self.hub.entities:
            # Removed on the hub (the registry entry goes too): unavailable.
            self.async_write_ha_state()
            return
        self.record = self.hub.entities[self.uid]
        self._set_name(self.record)
        self._apply_record(self.record)
        self._apply_state(self.state_msg)
        self.async_write_ha_state()

    async def command(self, command: str, **params: Any) -> Any:
        """`entities/command` for this entity."""
        return await self.hub.async_command(self.uid, command, params)


def hub_device_info(hub: ZigbeeRsHub) -> DeviceInfo:
    """Device info of the hub itself."""
    return DeviceInfo(identifiers={hub.hub_identifier})


class HubEntity(Entity):
    """An entity of the hub itself (connection, network, permit join)."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, hub: ZigbeeRsHub, key: str) -> None:
        """Entity `key` of `hub`; `key` is also the translation key."""
        self.hub = hub
        self._attr_translation_key = key
        self._attr_unique_id = f"{hub.entry.entry_id}_{key}"
        self._attr_device_info = hub_device_info(hub)

    @property
    def available(self) -> bool:
        """Only while connected."""
        return self.hub.connected

    async def async_added_to_hass(self) -> None:
        """Follow the hub's connection and network state."""
        self.async_on_remove(self.hub.add_hub_listener(self._hub_update))

    @callback
    def _hub_update(self) -> None:
        self.async_write_ha_state()


class HubSettingEntity(HubEntity):
    """A setting of the hub (a config entity on the hub device), for administrators."""

    _attr_entity_category = EntityCategory.CONFIG

    async def async_added_to_hass(self) -> None:
        """Also follow the hub's settings."""
        await super().async_added_to_hass()
        self.async_on_remove(self.hub.settings.add_listener(self._hub_update))

    async def async_check_admin(self) -> None:
        """Refuse a change a user who is not an administrator asked for.

        HA lets every user control entities; the hub's radio and bridge
        settings are an administrator's (automations and scripts, without a
        user, may change them).
        """
        context = self._context
        if context is None or context.user_id is None:
            return
        user = await self.hass.auth.async_get_user(context.user_id)
        if user is None or not user.is_admin:
            raise Unauthorized(context=context, user_id=context.user_id, entity_id=self.entity_id)


def setup_automations(
    entry: ConfigEntry,
    platform: str,
    async_add_entities: AddEntitiesCallback,
    factory: Callable[[ZigbeeRsHub, str], Entity],
) -> None:
    """One entity per hub automation, now and whenever the hub adds one."""
    hub: ZigbeeRsHub = entry.runtime_data

    @callback
    def add(rule_ids: list[str]) -> None:
        async_add_entities([factory(hub, r) for r in rule_ids])

    hub.register_automation_platform(platform, add)


class AutomationEntity(Entity):
    """An entity of one of the hub's local automations (on the hub device)."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, hub: ZigbeeRsHub, rule_id: str, suffix: str = "") -> None:
        """Entity of automation `rule_id`."""
        self.hub = hub
        self.rule_id = rule_id
        self._attr_unique_id = f"{hub.entry.entry_id}_automation_{rule_id}{suffix}"
        self._attr_device_info = hub_device_info(hub)
        self._attr_translation_placeholders = {"name": self._rule_name}

    @property
    def rule(self) -> dict[str, Any]:
        """The hub's record of the automation (empty once removed)."""
        return self.hub.automations.get(self.rule_id) or {}

    @property
    def _rule_name(self) -> str:
        return str(self.rule.get("name") or self.rule_id)

    @property
    def available(self) -> bool:
        """Connected, and the hub still has the automation."""
        return self.hub.connected and self.rule_id in self.hub.automations

    async def async_added_to_hass(self) -> None:
        """Follow the automation's record and the connection."""
        self.async_on_remove(self.hub.add_listener(automation_key(self.rule_id), self._update))

    @callback
    def _update(self) -> None:
        if self.rule and self._attr_translation_placeholders.get("name") != self._rule_name:
            self._attr_translation_placeholders = {"name": self._rule_name}
            # HA caches the name it built from the placeholders.
            self.__dict__.pop("name", None)
        if self.hass is not None and self.entity_id:
            self.async_write_ha_state()
