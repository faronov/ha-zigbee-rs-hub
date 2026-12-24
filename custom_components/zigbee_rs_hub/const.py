"""Constants of the zigbee-rs hub integration."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

from homeassistant.const import Platform

DOMAIN: Final = "zigbee_rs_hub"
# The hub's name for people when nobody named it (hub.py `display_name`).
HUB_NAME: Final = "zigbee-rs hub"


def default_title(host: str) -> str:
    """The config entry title a manual set-up gives a hub: its address."""
    return f"{HUB_NAME} ({host})"


def is_default_title(title: str) -> bool:
    """A title `default_title` made, of whatever address the hub had."""
    return title.startswith(f"{HUB_NAME} (") and title.endswith(")")


DEFAULT_PORT: Final = 80
DEFAULT_PATH: Final = "/api"
CONF_PATH: Final = "path"
# Option: give the hub Home Assistant's time zone (`hub/time/set`); on for
# entries made since, off for older ones.
CONF_SYNC_TIME_ZONE: Final = "sync_time_zone"
# Option: an image entity per device with Zigbee2MQTT's picture of its model
# (pictures.py); off by default: zigbee2mqtt.io is the one outside resource.
CONF_DEVICE_PICTURES: Final = "device_pictures"

# Subscription topics (device-support spec 14.1).
TOPICS: Final = ["devices", "entities", "events"]

REQUEST_TIMEOUT: Final = 10.0
# Commands wait for the device's confirmation (spec 14.3).
COMMAND_TIMEOUT: Final = 20.0
# Liveness request interval on an idle connection.
KEEPALIVE: Final = 60.0
# The largest message taken from the hub (a larger one closes the
# connection, which is opened again). The hub's messages have no fixed size:
# a subscription snapshot of 200 catalog devices with 17 entities each is
# 1.95 MB, about 10 KB a device (hub docs/device-support.md 14.1 "Flow
# control"); this leaves room for some 3 000 such devices. The hub sends a
# snapshot as fragments; the limit is on the whole message.
MAX_MESSAGE: Final = 32 * 1024 * 1024
RECONNECT_MIN: Final = 1.0
RECONNECT_MAX: Final = 60.0

PERMIT_JOIN_DEFAULT: Final = 254

# Hub platform names (spec 4.3, and `scene` of group scenes, 14.9) → HA
# platforms; `update` comes from the hub's OTA server (`ota/*`, one entity
# per device with an OTA client, 14.11), `image` from the option
# `device_pictures`, `alarm_control_panel` from the hub's alarm panel
# (`alarm/*`, API 1.16).
PLATFORMS: Final = [
    Platform.ALARM_CONTROL_PANEL,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.COVER,
    Platform.EVENT,
    Platform.FAN,
    Platform.IMAGE,
    Platform.LIGHT,
    Platform.LOCK,
    Platform.NUMBER,
    Platform.SCENE,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SIREN,
    Platform.SWITCH,
    Platform.TEXT,
    Platform.UPDATE,
    Platform.VALVE,
]

SERVICE_PERMIT_JOIN: Final = "permit_join"
# The hub's crash report and core dump into /config (crash.py; API 1.7).
SERVICE_SAVE_CRASH_REPORT: Final = "save_crash_report"
SERVICE_REINTERVIEW: Final = "reinterview_device"
SERVICE_RECONFIGURE: Final = "reconfigure_device"
# `devices/remove` with `force` or (API 1.6) `cancel`; administrators only.
SERVICE_REMOVE_DEVICE: Final = "remove_device"
SERVICE_UPDATE_CATALOG: Final = "update_catalog"
# Migration from ZHA / Zigbee2MQTT (docs/migration.md).
SERVICE_IMPORT_FROM_ZHA: Final = "import_from_zha"
SERVICE_COPY_NAMES_AREAS: Final = "copy_names_areas"

ATTR_DURATION: Final = "duration"
ATTR_INCLUDE_GP: Final = "include_gp"
# Permit join although the hub could not open its store (API 1.10).
ATTR_CONFIRM_UNSAVED: Final = "confirm_unsaved"
ATTR_CONFIG_ENTRY_ID: Final = "config_entry_id"
ATTR_FORCE: Final = "force"
ATTR_CANCEL: Final = "cancel"
ATTR_BASE_URL: Final = "base_url"

# Definitions catalog (device-support 9.3/9.4/9.6): for a hub that does not
# download it itself (no TLS: the 4 MB S3, the lite edition, the SLZB-06;
# hubs before API 1.11) the integration fetches the signed release files and
# uploads them, in the background unless the option is off.
CATALOG_DEFAULT_BASE: Final = "https://faronov.github.io/zigbee-rs-definitions/latest"
# Option: fetch catalog files for the hub automatically (default on).
CONF_CATALOG_ASSIST: Final = "catalog_assist"
# A hub that downloads itself but has not managed for this long (with an
# error): the integration fetches for it (the hub may have no route out).
CATALOG_SELF_FETCH_STALE: Final = timedelta(hours=36)
# ... or, when it never succeeded (no age), after this many failed attempts
# in a row (15 min, 30 min, 1 h apart).
CATALOG_SELF_FETCH_FAILURES: Final = 3
# Decoded bytes per `catalog/upload_chunk`: the most the hub accepts (without
# PSRAM it holds the frame, the parsed request and the decoded bytes at once).
CATALOG_CHUNK: Final = 4 * 1024
# Largest release file the integration downloads.
CATALOG_MAX_FILE: Final = 4 * 1024 * 1024
CATALOG_DOWNLOAD_TIMEOUT: Final = 120.0
CATALOG_CHUNK_TIMEOUT: Final = 30.0
# A commit verifies (and for a bank decodes) the whole file in flash.
CATALOG_COMMIT_TIMEOUT: Final = 180.0
# How long an interrupted upload waits for the hub to come back.
CATALOG_RECONNECT_WAIT: Final = 120.0
CATALOG_RESUMES: Final = 3
# First check after set-up, then daily (`auto_update`).
CATALOG_FIRST_CHECK: Final = 120.0
CATALOG_INTERVAL: Final = timedelta(days=1)
# `definition_needed` (`auto_fetch`): one attempt per device per hour,
# events of a burst handled together.
CATALOG_FETCH_RETRY: Final = 3600.0
CATALOG_FETCH_DEBOUNCE: Final = 2.0

# Entity keys that are the device's main feature: the entity takes the
# device name (HA's `has_entity_name` with `name = None`).
PRIMARY_KEYS: Final = frozenset(
    {"light", "switch", "cover", "lock", "thermostat", "fan", "siren", "valve"}
)

# (platform, key) pairs with a translation in strings.json
# (`entity.<platform>.<key>`); other keys without a name are humanised.
TRANSLATED_KEYS: Final = frozenset(
    {
        ("button", "identify"),
        ("event", "action"),
        ("event", "lock_event"),
        ("number", "local_temperature_calibration"),
        ("number", "occupancy_timeout"),
        ("number", "on_level"),
        ("number", "transition"),
        ("select", "indicator_mode"),
        ("select", "keypad_lockout"),
        ("select", "power_on_behavior"),
        ("select", "power_outage_memory"),
        ("select", "temperature_display_mode"),
        ("sensor", "last_seen"),
        ("sensor", "linkquality"),
        ("sensor", "pi_heating_demand"),
        ("sensor", "rssi"),
        ("sensor", "switch_off_reason"),
        ("switch", "child_lock"),
        ("switch", "power_outage_memory"),
    }
)

# Hub events on HA's bus (monitor.py): device life cycle (`type`: joined,
# left, removed, interview, definition…; logbook entries) and button/remote
# actions of event entities (device triggers, device_trigger.py).
EVENT_HUB: Final = f"{DOMAIN}_event"
EVENT_ACTION: Final = f"{DOMAIN}_action"
# A device's leave or rejoin event at most once in this time.
EVENT_DEDUPE: Final = timedelta(seconds=60)
# Repair issues: how long a condition lasts before it is reported, and how
# often the time-based ones are checked.
REPAIR_INTERVIEW_PARTIAL: Final = timedelta(hours=2)
REPAIR_DEVICE_OFFLINE: Final = timedelta(hours=24)
REPAIR_DEVICE_LEFT: Final = timedelta(minutes=10)
REPAIR_CHECK_INTERVAL: Final = timedelta(minutes=5)
# A device two hubs list is asked about after this (s): not while a hub restarts.
TWO_HUBS_DELAY: Final = 120.0

TO_REDACT: Final = {
    "token",
    "key",
    "keys",
    "network_key",
    "link_key",
    "install_code",
    "security_key",
    "gpd_key",
    "tc_link_key",
    "hashed_tclk",
    "password",
}

# Backups of the hub's network and data, kept in Home Assistant (backup.py).
SERVICE_BACKUP_NOW: Final = "backup_now"
SERVICE_RESTORE_BACKUP: Final = "restore_backup"
SERVICE_LIST_BACKUPS: Final = "list_backups"
SERVICE_DELETE_BACKUPS: Final = "delete_backups"
CONF_BACKUP_INTERVAL: Final = "backup_interval"
CONF_BACKUP_KEEP: Final = "backup_keep"
CONF_BACKUP_ON_CHANGE: Final = "backup_on_change"
# Hours between scheduled backups (0: none) and how many files are kept.
BACKUP_INTERVAL_DEFAULT: Final = 24
BACKUP_KEEP_DEFAULT: Final = 10

# Firmware of the hub and of its NCP (firmware.py).
SERVICE_NCP_UPDATE: Final = "ncp_update"
# The Dongle Max's first self-update writes over SONOFF's application.
CONF_REPLACE_STOCK: Final = "replace_stock_firmware"
