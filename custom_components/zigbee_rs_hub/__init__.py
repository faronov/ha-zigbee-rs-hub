"""The zigbee-rs hub integration: the hub's WebSocket JSON API in Home Assistant."""

from __future__ import annotations

import logging
import os

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, EVENT_CORE_CONFIG_UPDATE
from homeassistant.core import (
    Event,
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.typing import ConfigType

from . import backup, firmware, network_services, owners, zha_import
from .api import HubError, InvalidAuth
from .const import (
    ATTR_BASE_URL,
    ATTR_CANCEL,
    ATTR_CONFIG_ENTRY_ID,
    ATTR_CONFIRM_UNSAVED,
    ATTR_DURATION,
    ATTR_FORCE,
    ATTR_INCLUDE_GP,
    DOMAIN,
    PERMIT_JOIN_DEFAULT,
    PLATFORMS,
    SERVICE_COPY_NAMES_AREAS,
    SERVICE_IMPORT_FROM_ZHA,
    SERVICE_PERMIT_JOIN,
    SERVICE_RECONFIGURE,
    SERVICE_REINTERVIEW,
    SERVICE_REMOVE_DEVICE,
    SERVICE_SAVE_CRASH_REPORT,
    SERVICE_UPDATE_CATALOG,
)
from .crash import CoredumpView
from .hub import ListedElsewhere, RemovalIncomplete, ZigbeeRsHub
from .monitor import async_delete_entry_issues

_LOGGER = logging.getLogger(__name__)

type ZigbeeRsHubConfigEntry = ConfigEntry[ZigbeeRsHub]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

ATTR_DEVICE_ID = "device_id"

PERMIT_JOIN_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(ATTR_DURATION, default=PERMIT_JOIN_DEFAULT): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=254)
        ),
        vol.Optional(ATTR_INCLUDE_GP, default=False): cv.boolean,
        vol.Optional(ATTR_DEVICE_ID): cv.string,
        vol.Optional(ATTR_CONFIRM_UNSAVED, default=False): cv.boolean,
    }
)
DEVICE_SCHEMA = vol.Schema({vol.Required(ATTR_DEVICE_ID): cv.string})


def _force_or_cancel(data: dict) -> dict:
    if data[ATTR_FORCE] and data[ATTR_CANCEL]:
        raise vol.Invalid("force and cancel exclude each other")
    return data


REMOVE_DEVICE_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Required(ATTR_DEVICE_ID): cv.string,
            vol.Optional(ATTR_FORCE, default=False): cv.boolean,
            vol.Optional(ATTR_CANCEL, default=False): cv.boolean,
        }
    ),
    _force_or_cancel,
)
IMPORT_FROM_ZHA_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional("apply", default=False): cv.boolean,
        vol.Optional("database"): cv.string,
        vol.Optional("backup"): cv.string,
        vol.Optional("force", default=False): cv.boolean,
        vol.Optional("confirm", default=False): cv.boolean,
        vol.Optional("confirm_ieee_write_once", default=False): cv.boolean,
        vol.Optional("confirm_fewer_keys", default=False): cv.boolean,
        vol.Optional("keep_ieee", default=False): cv.boolean,
        vol.Optional("skip_backup", default=False): cv.boolean,
        vol.Optional("remove_missing", default=False): cv.boolean,
        vol.Optional("reconfigure", default="auto"): vol.In(["auto", "always", "never"]),
    }
)
COPY_NAMES_AREAS_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional("overwrite", default=False): cv.boolean,
    }
)
SAVE_CRASH_REPORT_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional("record"): vol.All(vol.Coerce(int), vol.Range(min=1)),
    }
)
UPDATE_CATALOG_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(ATTR_FORCE, default=False): cv.boolean,
        vol.Optional(ATTR_BASE_URL): cv.url,
    }
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the services."""
    await owners.async_owners(hass).async_load()

    def loaded_hubs() -> list[ZigbeeRsHub]:
        return [e.runtime_data for e in hass.config_entries.async_loaded_entries(DOMAIN)]

    def hub_of_device(device_id: str) -> tuple[ZigbeeRsHub, str]:
        if (found := owners.hub_of_device(hass, device_id)) is not None:
            return found
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="unknown_device",
            translation_placeholders={"device_id": device_id},
        )

    async def permit_join(call: ServiceCall) -> None:
        target = None
        if device_id := call.data.get(ATTR_DEVICE_ID):
            hub, target = hub_of_device(device_id)
            hubs = [hub]
        else:
            hubs = loaded_hubs()
            if entry_id := call.data.get(ATTR_CONFIG_ENTRY_ID):
                hubs = [h for h in hubs if h.entry.entry_id == entry_id]
        if not hubs:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_hub")
        for hub in hubs:
            await hub.async_permit_join(
                call.data[ATTR_DURATION],
                call.data[ATTR_INCLUDE_GP],
                target,
                confirm_unsaved=call.data[ATTR_CONFIRM_UNSAVED],
            )

    async def device_request(call: ServiceCall, req_type: str) -> None:
        hub, ident = hub_of_device(call.data[ATTR_DEVICE_ID])
        await hub.async_request(req_type, timeout=60.0, device=ident)

    async def reinterview(call: ServiceCall) -> None:
        await device_request(call, "devices/reinterview")

    async def reconfigure(call: ServiceCall) -> None:
        await device_request(call, "devices/reconfigure")

    async def remove_device(call: ServiceCall) -> ServiceResponse:
        hub, ident = hub_of_device(call.data[ATTR_DEVICE_ID])
        cancel = call.data[ATTR_CANCEL]
        if cancel and not hub.supports_removal_wait:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="removal_cancel_unsupported"
            )
        answer = await hub.async_remove_request(ident, force=call.data[ATTR_FORCE], cancel=cancel)
        deadline = hub.hub_time(answer.get("deadline"))
        return {
            "device": ident,
            "status": answer["status"],
            "deadline": deadline.isoformat() if deadline else None,
            # Another hub lists it too (it moved): the device is that one's now.
            **({"listed_by": answer["listed_by"]} if "listed_by" in answer else {}),
        }

    async def update_catalog(call: ServiceCall) -> None:
        hubs = loaded_hubs()
        if entry_id := call.data.get(ATTR_CONFIG_ENTRY_ID):
            hubs = [h for h in hubs if h.entry.entry_id == entry_id]
        if not hubs:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_hub")
        hubs = [h for h in hubs if h.catalog.supported]
        if not hubs:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_catalog")
        errors = []
        for hub in hubs:
            try:
                await hub.catalog.async_update(
                    force=call.data[ATTR_FORCE], base_url=call.data.get(ATTR_BASE_URL)
                )
            except HomeAssistantError as err:
                errors.append(f"{hub.entry.title}: {err}")
        if errors:
            raise HomeAssistantError("; ".join(errors))

    def one_hub(call: ServiceCall) -> ZigbeeRsHub:
        hubs = loaded_hubs()
        if entry_id := call.data.get(ATTR_CONFIG_ENTRY_ID):
            hubs = [h for h in hubs if h.entry.entry_id == entry_id]
        if not hubs:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_hub")
        if len(hubs) > 1:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="one_hub")
        return hubs[0]

    async def import_from_zha(call: ServiceCall) -> ServiceResponse:
        return await zha_import.async_import_from_zha(hass, one_hub(call), dict(call.data))

    async def copy_names_areas(call: ServiceCall) -> ServiceResponse:
        return await zha_import.async_copy_names_areas(hass, one_hub(call), call.data["overwrite"])

    async def save_crash_report(call: ServiceCall) -> ServiceResponse:
        hub = one_hub(call)
        await hub.crashes.async_refresh()
        if not hub.crashes.supported:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="no_crash_reports"
            )
        record = call.data.get("record") or max(hub.crashes.records, default=None)
        if record is None:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_crash")
        return {"record": record, **await hub.crashes.async_save(record)}

    # Both read files and use the hub's token: administrators only.
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_IMPORT_FROM_ZHA,
        import_from_zha,
        IMPORT_FROM_ZHA_SCHEMA,
        SupportsResponse.OPTIONAL,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_COPY_NAMES_AREAS,
        copy_names_areas,
        COPY_NAMES_AREAS_SCHEMA,
        SupportsResponse.OPTIONAL,
    )
    # Writes into /config: administrators only.
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_SAVE_CRASH_REPORT,
        save_crash_report,
        SAVE_CRASH_REPORT_SCHEMA,
        SupportsResponse.OPTIONAL,
    )
    # The core dump of a crash as a download (the fix flow's link; administrators).
    hass.http.register_view(CoredumpView())
    # The device leaves the network (and is forgotten at once with force).
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_REMOVE_DEVICE,
        remove_device,
        REMOVE_DEVICE_SCHEMA,
        SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(DOMAIN, SERVICE_PERMIT_JOIN, permit_join, PERMIT_JOIN_SCHEMA)
    hass.services.async_register(
        DOMAIN, SERVICE_UPDATE_CATALOG, update_catalog, UPDATE_CATALOG_SCHEMA
    )
    hass.services.async_register(DOMAIN, SERVICE_REINTERVIEW, reinterview, DEVICE_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_RECONFIGURE, reconfigure, DEVICE_SCHEMA)
    network_services.async_setup_services(hass)
    backup.async_setup_services(hass)
    firmware.async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ZigbeeRsHubConfigEntry) -> bool:
    """Connect to the hub and set up the platforms."""
    hub = ZigbeeRsHub(hass, entry, async_get_clientsession(hass))
    try:
        await hub.async_connect()
    except InvalidAuth as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except HubError as err:
        await hub.async_stop()
        raise ConfigEntryNotReady(
            f"zigbee-rs hub at {entry.data[CONF_HOST]}:{entry.data[CONF_PORT]}: {err}"
        ) from err
    entry.runtime_data = hub
    _adopt_coordinator_ieee(hass, entry, hub)
    entry.async_on_unload(hub.async_stop)
    await hub.backups.async_load()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    for cancel in [*hub.catalog.async_start(), *hub.backups.async_start()]:
        entry.async_on_unload(cancel)
    for cancel in hub.monitor.async_start():
        entry.async_on_unload(cancel)

    @callback
    def time_zone_changed(_event: Event) -> None:
        entry.async_create_task(hass, hub.async_sync_time_zone(), f"{DOMAIN} time zone")

    async def options_updated(_hass: HomeAssistant, _entry: ConfigEntry) -> None:
        await hub.async_sync_time_zone()

    entry.async_on_unload(hass.bus.async_listen(EVENT_CORE_CONFIG_UPDATE, time_zone_changed))
    entry.async_on_unload(entry.add_update_listener(options_updated))
    return True


@callback
def _adopt_coordinator_ieee(
    hass: HomeAssistant, entry: ZigbeeRsHubConfigEntry, hub: ZigbeeRsHub
) -> None:
    """Entries made against a hub without `hub/info` move to the IEEE later."""
    ieee = hub.coordinator_ieee
    if ieee is None or entry.unique_id == ieee:
        return
    if any(
        e.unique_id == ieee
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.entry_id != entry.entry_id
    ):
        _LOGGER.warning("Another entry already uses the hub %s", ieee)
        return
    hass.config_entries.async_update_entry(entry, unique_id=ieee)


async def async_unload_entry(hass: HomeAssistant, entry: ZigbeeRsHubConfigEntry) -> bool:
    """Unload the platforms and close the connection."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """The entry is deleted: its repair issues go too (the crash issue persists).

    Its backups stay: the network's keys and frame counters are what a
    replacement radio or a re-added hub needs (`restore_backup` with
    `<entry id>/<file>`); `delete_backups` deletes them.
    """
    async_delete_entry_issues(hass, entry.entry_id)
    await owners.async_owners(hass).async_entry_deleted(entry)
    directory = os.path.join(backup.backups_root(hass), entry.entry_id)
    if await hass.async_add_executor_job(os.path.isdir, directory):
        _LOGGER.info(
            "The backups of the removed hub %s stay in %s (restore_backup with "
            "%s/<file>; delete_backups deletes them)",
            entry.title,
            directory,
            entry.entry_id,
        )
        await backup.async_reload_all(hass)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ZigbeeRsHubConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """HA's "Delete device": remove it from the Zigbee network and the hub.

    API 1.6 hubs keep a device until it confirms its leave: a sleeping
    device's removal waits until it wakes up, a device that does not leave
    stays. Both raise `RemovalIncomplete` (its message is shown) and keep
    the device in HA; a repair issue follows the removal (force it, or keep
    the device) and the device goes from HA once the hub removed it. A
    device that moved here from a hub that still lists it goes to that one's
    entry then, and the error says so.
    """
    hub = entry.runtime_data
    if hub.hub_identifier in device_entry.identifiers:
        return False
    for domain, ident in device_entry.identifiers:
        if domain != DOMAIN:
            continue
        if ident not in hub.devices:
            # Already gone from the hub: only the HA entry is left.
            hub.owners.released(hub, ident)
            await hub.async_check_removed(ident)
            return True
        try:
            await hub.async_remove_device(ident)
        except (RemovalIncomplete, ListedElsewhere):
            raise
        except HomeAssistantError as err:
            _LOGGER.error("Could not remove %s: %s", ident, err)
            return False
        return True
    return True
