"""Device pictures (option `device_pictures`): an image entity per device."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from homeassistant.components.image import ImageEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later

from . import ZigbeeRsHubConfigEntry
from .const import CONF_DEVICE_PICTURES, DOMAIN
from .hub import ZigbeeRsHub
from .pictures import Outcome, Picture, picture_store, picture_urls

PICTURE_SUFFIX = "_picture"
# Zigbee and Green Power devices; groups have no definition.
PICTURE_DEVICES = ("zb:", "gp:")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ZigbeeRsHubConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Picture entities while the option is on; none (removed) while it is off."""
    pictures = DevicePictures(hass, entry, async_add_entities)
    entry.async_on_unload(entry.runtime_data.add_device_listener(pictures.device_changed))
    entry.async_on_unload(entry.add_update_listener(pictures.options_updated))
    pictures.apply_option()


@callback
def async_remove_picture_entities(
    hass: HomeAssistant, entry: ConfigEntry, device_id: str | None = None
) -> None:
    """Remove the entry's picture entities (or a device's) from the entity registry."""
    reg = er.async_get(hass)
    if device_id is not None:
        unique_id = f"{device_id}{PICTURE_SUFFIX}"
        if entity_id := reg.async_get_entity_id("image", DOMAIN, unique_id):
            reg.async_remove(entity_id)
        return
    for ent in er.async_entries_for_config_entry(reg, entry.entry_id):
        if ent.domain == "image" and ent.unique_id.endswith(PICTURE_SUFFIX):
            reg.async_remove(ent.entity_id)


class DevicePictures:
    """Adds a picture entity per device while the option is on."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ZigbeeRsHubConfigEntry,
        async_add_entities: AddEntitiesCallback,
    ) -> None:
        """Pictures of `entry`'s devices."""
        self.hass = hass
        self.entry = entry
        self.hub: ZigbeeRsHub = entry.runtime_data
        self._add = async_add_entities
        self.enabled = False
        self._created: set[str] = set()
        self._listeners: dict[str, list[Callable[[], None]]] = {}

    async def options_updated(self, _hass: HomeAssistant, _entry: ConfigEntry) -> None:
        """The entry changed: follow the option."""
        self.apply_option()

    @callback
    def apply_option(self) -> None:
        """Add the entities when the option is on, remove them when it is off."""
        self.enabled = bool(self.entry.options.get(CONF_DEVICE_PICTURES, False))
        if not self.enabled:
            self._created.clear()
            async_remove_picture_entities(self.hass, self.entry)
            return
        for device_id in list(self.hub.devices):
            self.device_changed(device_id)

    @callback
    def device_changed(self, device_id: str) -> None:
        """A device record arrived, changed or was removed."""
        for cb in list(self._listeners.get(device_id, [])):
            cb()
        if device_id not in self.hub.devices or not self.hub.owns(device_id):
            # Its entity goes with the HA device; a new join adds it again.
            self._created.discard(device_id)
            return
        if not self.enabled:
            # The hub it moved here from had the option on.
            async_remove_picture_entities(self.hass, self.entry, device_id)
        if (
            not self.enabled
            or device_id in self._created
            or not device_id.startswith(PICTURE_DEVICES)
        ):
            return
        self._created.add(device_id)
        self._add([DevicePicture(self.hass, self.hub, device_id, self._listeners)])


class DevicePicture(ImageEntity):
    """Zigbee2MQTT's picture of the device's model; unavailable without one."""

    _attr_has_entity_name = True
    _attr_translation_key = "picture"

    def __init__(
        self,
        hass: HomeAssistant,
        hub: ZigbeeRsHub,
        device_id: str,
        listeners: dict[str, list[Callable[[], None]]],
    ) -> None:
        """Picture of hub device `device_id`."""
        super().__init__(hass)
        self.hub = hub
        self.device_id = device_id
        self._listeners = listeners
        self._attr_unique_id = f"{device_id}{PICTURE_SUFFIX}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, device_id)})
        self.urls: list[str] = []
        self.picture: Picture | None = None
        self._loading: asyncio.Task[None] | None = None
        self._retry: CALLBACK_TYPE | None = None

    @property
    def available(self) -> bool:
        """While there is a picture."""
        return self.picture is not None

    async def async_image(self) -> bytes | None:
        """The picture."""
        return self.picture.content if self.picture is not None else None

    async def async_added_to_hass(self) -> None:
        """Follow the device record (its model and definition)."""
        cbs = self._listeners.setdefault(self.device_id, [])
        cbs.append(self._device_updated)
        self.async_on_remove(lambda: cbs.remove(self._device_updated))
        self.async_on_remove(self._stop)
        self._device_updated()

    @callback
    def _stop(self) -> None:
        if self._retry is not None:
            self._retry()
            self._retry = None
        if self._loading is not None:
            self._loading.cancel()
            self._loading = None

    @callback
    def _device_updated(self) -> None:
        urls = picture_urls(self.hub.devices.get(self.device_id) or {})
        if urls == self.urls:
            return
        self.urls = urls
        self._load()

    @callback
    def _load(self, _now: object = None) -> None:
        self._stop()
        self._loading = self.hass.async_create_background_task(
            self._async_load(), f"{DOMAIN} {self.device_id} picture"
        )

    async def _async_load(self) -> None:
        store = picture_store(self.hass)
        picture: Picture | None = None
        failed = False
        for url in self.urls:
            result = await store.async_get(url)
            if result is Outcome.MISSING:
                continue
            if result is Outcome.FAILED:
                failed = True
            else:
                picture = result
            break
        self._loading = None
        if failed:
            self._retry = async_call_later(self.hass, store.retry_in(), self._load)
        if picture != self.picture:
            self.picture = picture
            if picture is not None:
                self._attr_content_type = picture.content_type
                self._attr_image_last_updated = picture.updated
        self.async_write_ha_state()
