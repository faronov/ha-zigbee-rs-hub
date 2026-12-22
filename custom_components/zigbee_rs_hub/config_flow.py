"""Config flow: host, port and API token of a zigbee-rs hub."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import logging
import time
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.hassio import HassioServiceInfo
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .api import (
    CannotConnect,
    HubClient,
    HubError,
    InvalidAuth,
    LinkError,
    UnsupportedApi,
    async_link,
    hub_url,
)
from .const import (
    BACKUP_INTERVAL_DEFAULT,
    BACKUP_KEEP_DEFAULT,
    CONF_BACKUP_INTERVAL,
    CONF_BACKUP_KEEP,
    CONF_BACKUP_ON_CHANGE,
    CONF_CATALOG_ASSIST,
    CONF_DEVICE_PICTURES,
    CONF_PATH,
    CONF_REPLACE_STOCK,
    CONF_SYNC_TIME_ZONE,
    DEFAULT_PATH,
    DEFAULT_PORT,
    DOMAIN,
    default_title,
    is_default_title,
)
from .hub import async_fetch_info

_LOGGER = logging.getLogger(__name__)

# How long the hub of a discovered add-on is asked for its coordinator's
# IEEE address (the unique ID; known once its radio is up), and how often.
DISCOVERY_READY_WAIT = 25.0
DISCOVERY_READY_POLL = 2.5

# How long the link step waits for the hub to take its request before it
# shows the button's prompt.
LINK_START_WAIT = 10.0
# The hub's codes of a link that gave no token, as the token step's errors.
LINK_ERRORS = ("unsupported", "forbidden", "timeout", "busy", "conflict")


def _schema(defaults: Mapping[str, Any], with_token: bool = True) -> vol.Schema:
    fields: dict[Any, Any] = {
        vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, "")): str,
        vol.Required(CONF_PORT, default=defaults.get(CONF_PORT, DEFAULT_PORT)): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=65535)
        ),
    }
    if with_token:
        fields[vol.Required(CONF_TOKEN, default=defaults.get(CONF_TOKEN, ""))] = str
    return vol.Schema(fields)


class ZigbeeRsHubConfigFlow(ConfigFlow, domain=DOMAIN):
    """Manual set-up, the hub of a zigbee-rs hub add-on (Supervisor discovery), or a hub on the LAN (zeroconf).

    The ESP hubs advertise their API as `_zigbee-rs-hub._tcp` (TXT `id`:
    the coordinator's IEEE address, the unique ID) once their radio is up;
    the token comes from the hub's link button or is typed in.
    """

    VERSION = 1

    _discovered: dict[str, Any]
    _addon: str
    _link_task: asyncio.Task[str] | None = None
    _link_prompt: str = ""
    _link_error: str | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Options of an entry."""
        return ZigbeeRsHubOptionsFlow()

    async def _probe(self, data: Mapping[str, Any]) -> dict[str, Any]:
        """Connect, authenticate and read the identity; raises `HubError`."""
        client = HubClient(
            async_get_clientsession(self.hass),
            hub_url(data[CONF_HOST], data[CONF_PORT], data.get(CONF_PATH, DEFAULT_PATH)),
            data[CONF_TOKEN],
        )
        await client.connect()
        try:
            return await async_fetch_info(client)
        finally:
            await client.close()

    async def _probe_ready(self, data: Mapping[str, Any]) -> dict[str, Any]:
        """`_probe`, asking again while the hub has no coordinator IEEE.

        For `DISCOVERY_READY_WAIT`: the add-on's radio may be coming up.
        """
        client = HubClient(
            async_get_clientsession(self.hass),
            hub_url(data[CONF_HOST], data[CONF_PORT], data.get(CONF_PATH, DEFAULT_PATH)),
            data[CONF_TOKEN],
        )
        await client.connect()
        try:
            until = time.monotonic() + DISCOVERY_READY_WAIT
            while True:
                info = await async_fetch_info(client)
                if info.get("coordinator_ieee") or time.monotonic() >= until:
                    return info
                await asyncio.sleep(DISCOVERY_READY_POLL)
        finally:
            await client.close()

    async def _try(
        self, data: Mapping[str, Any], errors: dict[str, str], *, ready: bool = False
    ) -> dict[str, Any] | None:
        try:
            return await (self._probe_ready(data) if ready else self._probe(data))
        except InvalidAuth:
            errors["base"] = "invalid_auth"
        except CannotConnect:
            errors["base"] = "cannot_connect"
        except UnsupportedApi:
            errors["base"] = "unsupported_api"
        except HubError:
            _LOGGER.exception("Unexpected answer from the hub")
            errors["base"] = "unknown"
        return None

    @staticmethod
    def _unique_id(data: Mapping[str, Any], info: Mapping[str, Any]) -> str:
        return info.get("coordinator_ieee") or f"{data[CONF_HOST]}:{data[CONF_PORT]}"

    @callback
    def _retitle(self, host: str) -> None:
        """A default title (made from the address) of this unique ID's entry follows `host`."""
        entry = self.hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, self.unique_id)
        if entry is not None and is_default_title(entry.title):
            self.hass.config_entries.async_update_entry(entry, title=default_title(host))

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Host, port and token."""
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input[CONF_HOST] = user_input[CONF_HOST].strip()
            info = await self._try(user_input, errors)
            if info is not None:
                await self.async_set_unique_id(self._unique_id(user_input, info))
                self._retitle(user_input[CONF_HOST])
                self._abort_if_unique_id_configured(
                    updates={CONF_HOST: user_input[CONF_HOST], CONF_PORT: user_input[CONF_PORT]}
                )
                return self.async_create_entry(
                    title=default_title(user_input[CONF_HOST]),
                    data={**user_input, CONF_PATH: DEFAULT_PATH},
                    options={CONF_SYNC_TIME_ZONE: True},
                )
        return self.async_show_form(
            step_id="user", data_schema=_schema(user_input or {}), errors=errors
        )

    async def async_step_hassio(self, discovery_info: HassioServiceInfo) -> ConfigFlowResult:
        """The zigbee-rs hub add-on announced its hub: host, port, path and token."""
        cfg = discovery_info.config
        try:
            data = {
                CONF_HOST: str(cfg[CONF_HOST]),
                CONF_PORT: int(cfg.get(CONF_PORT, DEFAULT_PORT)),
                CONF_TOKEN: str(cfg[CONF_TOKEN]),
                CONF_PATH: str(cfg.get(CONF_PATH) or DEFAULT_PATH),
            }
        except (KeyError, TypeError, ValueError):
            return self.async_abort(reason="invalid_discovery_info")
        errors: dict[str, str] = {}
        info = await self._try(data, errors, ready=True)
        if info is None:
            return self.async_abort(reason=errors["base"])
        ieee = info.get("coordinator_ieee")
        if ieee:
            await self.async_set_unique_id(ieee)
            self._retitle(data[CONF_HOST])
            # The add-on's address and token win over what an entry kept.
            self._abort_if_unique_id_configured(
                updates={k: data[k] for k in (CONF_HOST, CONF_PORT, CONF_TOKEN, CONF_PATH)}
            )
        # An entry for the add-on's address is this hub: one added by hand
        # before the hub knew its IEEE (unique ID `host:port`), or, while
        # the hub does not know it (its radio is not up), any. It takes the
        # add-on's port, path and token (reloaded as by a unique ID match).
        for entry in self._async_current_entries(include_ignore=False):
            if entry.data.get(CONF_HOST) == data[CONF_HOST]:
                changed = self.hass.config_entries.async_update_entry(
                    entry, data={**entry.data, **data}
                )
                if changed and entry.state in (
                    ConfigEntryState.LOADED,
                    ConfigEntryState.SETUP_RETRY,
                ):
                    self.hass.config_entries.async_schedule_reload(entry.entry_id)
                return self.async_abort(reason="already_configured")
        if not ieee:
            # Without the coordinator's IEEE there is no unique ID, and a
            # `host:port` one would duplicate an entry once it is known: no
            # entry (the discovery comes again when Home Assistant starts).
            return self.async_abort(reason="not_ready")
        self._discovered = data
        self._addon = discovery_info.name
        self.context["title_placeholders"] = {"name": discovery_info.name}
        return await self.async_step_hassio_confirm()

    async def async_step_zeroconf(self, discovery_info: ZeroconfServiceInfo) -> ConfigFlowResult:
        """A hub announced its API on the LAN: the address and its coordinator's IEEE."""
        if discovery_info.ip_address.version != 4:
            return self.async_abort(reason="not_ipv4_address")
        host = str(discovery_info.ip_address)
        port = discovery_info.port or DEFAULT_PORT
        props = discovery_info.properties
        hub_id = str(props.get("id") or "").lower()
        if hub_id:
            await self.async_set_unique_id(hub_id)
            self._retitle(host)
            # The hub moved to another address: the entry follows it.
            self._abort_if_unique_id_configured(updates={CONF_HOST: host, CONF_PORT: port})
        # An entry for this address is this hub when it was added by
        # address before the hub knew its coordinator (unique ID
        # `host:port`), or when the hub announces no ID (an Avahi service
        # file); not one of another coordinator.
        for entry in self._async_current_entries(include_ignore=False):
            uid = entry.unique_id
            if entry.data.get(CONF_HOST) == host and (not hub_id or not uid or ":" in uid):
                return self.async_abort(reason="already_configured")
        self._discovered = {
            CONF_HOST: host,
            CONF_PORT: port,
            CONF_PATH: str(props.get("path") or DEFAULT_PATH),
        }
        name = discovery_info.name.split(".", 1)[0]
        self.context["title_placeholders"] = {"name": name}
        return await self.async_step_zeroconf_confirm()

    async def async_step_zeroconf_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add the discovered hub: with its link button, or with the token."""
        return self.async_show_menu(
            step_id="zeroconf_confirm",
            menu_options=["link", "token"],
            description_placeholders={"host": self._discovered[CONF_HOST]},
        )

    def _link_url(self) -> str:
        d = self._discovered
        return hub_url(d[CONF_HOST], d[CONF_PORT], d[CONF_PATH])

    async def async_step_link(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask the hub for its token and wait for someone to hold its button."""
        if self._link_task is None:
            waiting = asyncio.Event()

            def on_waiting(link: dict[str, Any]) -> None:
                self._link_prompt = str(link.get("press") or "")
                waiting.set()

            self._link_task = self.hass.async_create_task(
                async_link(async_get_clientsession(self.hass), self._link_url(), on_waiting),
                "zigbee_rs_hub link",
            )
            # The prompt once the hub waits for this request (not another
            # client's), or the link's early end (no button, refused).
            waited = asyncio.ensure_future(waiting.wait())
            await asyncio.wait(
                {self._link_task, waited},
                timeout=LINK_START_WAIT,
                return_when=asyncio.FIRST_COMPLETED,
            )
            waited.cancel()
        if not self._link_task.done():
            return self.async_show_progress(
                step_id="link",
                progress_action="link",
                progress_task=self._link_task,
                description_placeholders={"press": self._link_prompt or "-"},
            )
        task, self._link_task = self._link_task, None
        try:
            self._discovered[CONF_TOKEN] = task.result()
        except LinkError as err:
            _LOGGER.info("No token from the hub's link button: %s", err)
            self._link_error = f"link_{err.code}" if err.code in LINK_ERRORS else "link_failed"
            return self.async_show_progress_done(next_step_id="token")
        except CannotConnect as err:
            _LOGGER.info("No token from the hub's link button: %s", err)
            self._link_error = "cannot_connect"
            return self.async_show_progress_done(next_step_id="token")
        return self.async_show_progress_done(next_step_id="linked")

    async def async_step_linked(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The hub gave its token: add it."""
        errors: dict[str, str] = {}
        info = await self._try(self._discovered, errors)
        if info is None:
            self._link_error = errors["base"]
            return await self.async_step_token()
        return await self._create_discovered(info)

    async def async_step_token(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The API token of the discovered hub, typed in."""
        errors: dict[str, str] = {}
        if self._link_error is not None:
            errors["base"], self._link_error = self._link_error, None
        # Reached from the link's end, the input is the menu's choice.
        if user_input is not None and CONF_TOKEN in user_input:
            self._discovered[CONF_TOKEN] = user_input[CONF_TOKEN]
            info = await self._try(self._discovered, errors)
            if info is not None:
                return await self._create_discovered(info)
        return self.async_show_form(
            step_id="token",
            data_schema=vol.Schema({vol.Required(CONF_TOKEN): str}),
            errors=errors,
            description_placeholders={"host": self._discovered[CONF_HOST]},
        )

    async def _create_discovered(self, info: Mapping[str, Any]) -> ConfigFlowResult:
        """The discovered hub's entry, unless another flow added it meanwhile."""
        data = self._discovered
        await self.async_set_unique_id(self._unique_id(data, info), raise_on_progress=False)
        self._abort_if_unique_id_configured(
            updates={k: data[k] for k in (CONF_HOST, CONF_PORT, CONF_TOKEN, CONF_PATH)}
        )
        return self.async_create_entry(
            title=default_title(data[CONF_HOST]),
            data=data,
            options={CONF_SYNC_TIME_ZONE: True},
        )

    async def async_step_hassio_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add the hub of the add-on."""
        if user_input is not None:
            return self.async_create_entry(
                title=self._addon,
                data=self._discovered,
                options={CONF_SYNC_TIME_ZONE: True},
            )
        return self.async_show_form(
            step_id="hassio_confirm", description_placeholders={"addon": self._addon}
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """The hub refused the stored token."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a new token."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {**entry.data, CONF_TOKEN: user_input[CONF_TOKEN]}
            if await self._try(data, errors) is not None:
                return self.async_update_reload_and_abort(entry, data=data)
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_TOKEN): str}),
            errors=errors,
            description_placeholders={"host": entry.data[CONF_HOST]},
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """New address or token of the same hub."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {**entry.data, **user_input, CONF_HOST: user_input[CONF_HOST].strip()}
            info = await self._try(data, errors)
            if info is not None:
                ieee = info.get("coordinator_ieee")
                if ieee and entry.unique_id and ":" not in entry.unique_id:
                    await self.async_set_unique_id(ieee)
                    self._abort_if_unique_id_mismatch(reason="wrong_hub")
                if is_default_title(entry.title):
                    return self.async_update_reload_and_abort(
                        entry, data=data, title=default_title(data[CONF_HOST])
                    )
                return self.async_update_reload_and_abort(entry, data=data)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_schema(user_input or entry.data),
            errors=errors,
        )


# MQTT bridge fields of the options (mqtt/config/set); the password is
# write-only: never read back, never stored in the entry.
MQTT_FIELDS = ("enabled", "host", "port", "username", "base_topic")
# Optional texts the frontend leaves out when emptied: absent means "".
MQTT_CLEARABLE = ("host", "username")
MQTT_PASSWORD = "password"
MQTT_CLEAR_PASSWORD = "clear_password"
# Alarm panel fields of the options (alarm/config, hub API 1.16); its code is
# write-only like the MQTT password: never read back, never stored.
ALARM_FIELDS = ("enabled", "arm_requires_code", "exit_delay_s", "entry_delay_s")
ALARM_CODE = "code"
ALARM_CLEAR_CODE = "clear_code"


class ZigbeeRsHubOptionsFlow(OptionsFlow):
    """Time zone, backups, device pictures, the hub's MQTT bridge, alarm panel and firmware updates.

    Options flows are for administrators and their input is not fired on
    the event bus: the broker's address and credentials and the alarm
    panel's code go to the hub from here, not through entities.
    """

    def _hub(self) -> Any:
        """The loaded hub."""
        entry = self.config_entry
        return entry.runtime_data if entry.state is ConfigEntryState.LOADED else None

    def _mqtt_hub(self) -> Any:
        """The loaded hub, when it has the MQTT bridge."""
        hub = self._hub()
        if hub is None:
            return None
        return hub if hub.settings.supports_mqtt and hub.settings.mqtt is not None else None

    def _alarm_hub(self) -> Any:
        """The loaded hub, when it has the alarm panel (API 1.16, not zrh-gw03)."""
        hub = self._hub()
        return hub if hub is not None and hub.alarm.supported else None

    def _firmware_hub(self) -> Any:
        """The loaded hub, when it has the self-update API (the SONOFF Dongle Max)."""
        hub = self._hub()
        return (
            hub if hub is not None and "firmware" in (hub.info.get("maintenance") or []) else None
        )

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The menu: time zone, backups, device pictures and the catalog; the MQTT bridge, the alarm panel and the hub firmware where the hub has them."""
        menu = ["time_zone"]
        if self._mqtt_hub() is not None:
            menu.append("mqtt")
        if self._alarm_hub() is not None:
            menu.append("alarm_panel")
        menu.extend(["backups", "device_pictures", "catalog"])
        if self._firmware_hub() is not None:
            menu.append("hub_firmware")
        return self.async_show_menu(step_id="init", menu_options=menu)

    def _save(self, user_input: dict[str, Any]) -> ConfigFlowResult:
        return self.async_create_entry(data={**self.config_entry.options, **user_input})

    async def async_step_time_zone(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Whether the hub takes Home Assistant's time zone."""
        if user_input is not None:
            return self._save(user_input)
        current = self.config_entry.options.get(CONF_SYNC_TIME_ZONE, False)
        return self.async_show_form(
            step_id="time_zone",
            data_schema=vol.Schema({vol.Required(CONF_SYNC_TIME_ZONE, default=current): bool}),
        )

    async def async_step_backups(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """How often the network is backed up into Home Assistant, and how many are kept."""
        if user_input is not None:
            return self._save(user_input)
        options = self.config_entry.options
        return self.async_show_form(
            step_id="backups",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_BACKUP_INTERVAL,
                        default=options.get(CONF_BACKUP_INTERVAL, BACKUP_INTERVAL_DEFAULT),
                    ): vol.All(vol.Coerce(int), vol.Range(min=0, max=720)),
                    vol.Required(
                        CONF_BACKUP_KEEP, default=options.get(CONF_BACKUP_KEEP, BACKUP_KEEP_DEFAULT)
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=100)),
                    vol.Required(
                        CONF_BACKUP_ON_CHANGE, default=options.get(CONF_BACKUP_ON_CHANGE, True)
                    ): bool,
                }
            ),
        )

    async def async_step_device_pictures(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Whether devices get Zigbee2MQTT's picture of their model (from zigbee2mqtt.io)."""
        if user_input is not None:
            return self._save(user_input)
        current = self.config_entry.options.get(CONF_DEVICE_PICTURES, False)
        return self.async_show_form(
            step_id="device_pictures",
            data_schema=vol.Schema({vol.Required(CONF_DEVICE_PICTURES, default=current): bool}),
        )

    async def async_step_catalog(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Whether the integration fetches catalog files for the hub in the background."""
        if user_input is not None:
            return self._save(user_input)
        current = self.config_entry.options.get(CONF_CATALOG_ASSIST, True)
        return self.async_show_form(
            step_id="catalog",
            data_schema=vol.Schema({vol.Required(CONF_CATALOG_ASSIST, default=current): bool}),
        )

    async def async_step_hub_firmware(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Whether the hub's first self-update may replace SONOFF's firmware."""
        if self._firmware_hub() is None:
            return self.async_abort(reason="not_loaded")
        if user_input is not None:
            return self._save(user_input)
        current = self.config_entry.options.get(CONF_REPLACE_STOCK, False)
        return self.async_show_form(
            step_id="hub_firmware",
            data_schema=vol.Schema({vol.Required(CONF_REPLACE_STOCK, default=current): bool}),
        )

    async def async_step_mqtt(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Broker, credentials and base topic of the hub's MQTT bridge."""
        hub = self._mqtt_hub()
        if hub is None:
            return self.async_abort(reason="not_loaded")
        current: dict[str, Any] = hub.settings.mqtt
        errors: dict[str, str] = {}
        placeholders = {"error": ""}
        if user_input is not None:
            user_input["port"] = int(user_input["port"])
            for key in MQTT_CLEARABLE:
                user_input.setdefault(key, "")
            changes = {
                k: user_input[k]
                for k in MQTT_FIELDS
                if k in user_input and user_input[k] != current.get(k)
            }
            password = user_input.get(MQTT_PASSWORD) or ""
            if password:
                changes[MQTT_PASSWORD] = password
            elif user_input.get(MQTT_CLEAR_PASSWORD) or (
                # The hub keeps a password the request leaves out: it must not
                # go to another broker or with another user name.
                current.get("password_set") and ("host" in changes or "username" in changes)
            ):
                changes[MQTT_PASSWORD] = ""
            try:
                if changes:
                    await hub.settings.async_set_mqtt(**changes)
            except HomeAssistantError as err:
                errors["base"] = "mqtt_rejected"
                placeholders["error"] = str(err)
            else:
                return self.async_create_entry(data=dict(self.config_entry.options))
        values = {**current, **(user_input or {})}
        schema = vol.Schema(
            {
                vol.Required("enabled", default=bool(values.get("enabled"))): bool,
                # Suggested, not defaults: a default would fill a field the
                # user emptied (the frontend leaves it out) with the old value.
                vol.Optional("host"): TextSelector(),
                vol.Required("port", default=int(values.get("port") or 1883)): NumberSelector(
                    NumberSelectorConfig(min=1, max=65535, step=1, mode=NumberSelectorMode.BOX)
                ),
                vol.Optional("username"): TextSelector(),
                vol.Optional(MQTT_PASSWORD): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
                vol.Optional(MQTT_CLEAR_PASSWORD, default=False): bool,
                vol.Required(
                    "base_topic", default=str(values.get("base_topic") or "zigbee2mqtt")
                ): TextSelector(),
            }
        )
        return self.async_show_form(
            step_id="mqtt",
            data_schema=self.add_suggested_values_to_schema(
                schema, {k: str(values.get(k) or "") for k in MQTT_CLEARABLE}
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_alarm_panel(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The hub's alarm panel: on or off, its code, whether arming needs it, its delays."""
        hub = self._alarm_hub()
        if hub is None:
            return self.async_abort(reason="not_loaded")
        current: dict[str, Any] = hub.alarm.record
        errors: dict[str, str] = {}
        placeholders = {"error": ""}
        if user_input is not None:
            for key in ("exit_delay_s", "entry_delay_s"):
                user_input[key] = int(user_input[key])
            changes: dict[str, Any] = {
                k: user_input[k]
                for k in ALARM_FIELDS
                if k in user_input and user_input[k] != current.get(k)
            }
            if code := user_input.get(ALARM_CODE) or "":
                changes[ALARM_CODE] = code
            elif user_input.get(ALARM_CLEAR_CODE):
                # The hub disables a panel whose code is removed.
                changes[ALARM_CODE] = None
                changes.pop("enabled", None)
            try:
                if changes:
                    await hub.alarm.async_config(**changes)
            except HomeAssistantError as err:
                errors["base"] = "alarm_rejected"
                placeholders["error"] = str(err)
            else:
                return self.async_create_entry(data=dict(self.config_entry.options))
        # Never the code: the form shows the other values as they were.
        values = {**current, **{k: v for k, v in (user_input or {}).items() if k in ALARM_FIELDS}}
        delay = NumberSelector(
            NumberSelectorConfig(
                min=0, max=255, step=1, unit_of_measurement="s", mode=NumberSelectorMode.BOX
            )
        )
        return self.async_show_form(
            step_id="alarm_panel",
            data_schema=vol.Schema(
                {
                    vol.Required("enabled", default=values.get("enabled") is True): bool,
                    vol.Optional(ALARM_CODE): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                    vol.Optional(ALARM_CLEAR_CODE, default=False): bool,
                    vol.Required(
                        "arm_requires_code", default=values.get("arm_requires_code") is True
                    ): bool,
                    vol.Required(
                        "exit_delay_s", default=int(values.get("exit_delay_s") or 0)
                    ): delay,
                    vol.Required(
                        "entry_delay_s", default=int(values.get("entry_delay_s") or 0)
                    ): delay,
                }
            ),
            errors=errors,
            description_placeholders=placeholders,
        )
