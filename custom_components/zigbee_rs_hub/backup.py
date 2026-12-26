"""Backups of the hub's network and data, kept in Home Assistant.

The hub exports its network as an Open ZigBee Coordinator Backup with the
keys (`network/backup`, device-support 14.6): network key, Trust Center
link key, the NCP's link keys and frame counters, the devices and the
hub's groups. The hub has no export of its other data (device names,
automations, settings): a backup also holds a snapshot of them read from
the API (`hub_data`), for reference; a restore puts back the network.

Files: `.storage/zigbee_rs_hub_backups/<entry id>/<UTC time>_<reason>.json`,
mode 0600 in a 0700 directory. Home Assistant's own backups include
`.storage`, so they carry these files too. Backups are taken on a schedule
(option `backup_interval`, hours), after the network changed (a device
joined or left, a channel change, a restore; option `backup_on_change`),
before a restore and an NCP update, and by `zigbee_rs_hub.backup_now`; the
newest `backup_keep` files are kept, scheduled and change backups pruned
before the others (those before a restore or an update, the replaced
networks', manual ones), never the file a restore reads. The directory of a
removed entry stays (a disaster-recovery asset: a replacement dongle or a
re-added hub gets another entry ID): `restore_backup` reads any hub's
backups (`<entry id>/<file>`), `list_backups` lists them and
`delete_backups` deletes them. Keys are never logged.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
from datetime import datetime, timedelta
import json
import logging
import os
import re
import shutil
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from homeassistant.core import (
    CALLBACK_TYPE,
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.util import dt as dt_util

from . import link_keys
from .api import HubApiError, HubError
from .const import (
    ATTR_CONFIG_ENTRY_ID,
    BACKUP_INTERVAL_DEFAULT,
    BACKUP_KEEP_DEFAULT,
    CONF_BACKUP_INTERVAL,
    CONF_BACKUP_KEEP,
    CONF_BACKUP_ON_CHANGE,
    DOMAIN,
    SERVICE_BACKUP_NOW,
    SERVICE_DELETE_BACKUPS,
    SERVICE_LIST_BACKUPS,
    SERVICE_RESTORE_BACKUP,
)

if TYPE_CHECKING:
    from .hub import ZigbeeRsHub

_LOGGER = logging.getLogger(__name__)

FORMAT = "zigbee_rs_hub/backup"
FORMAT_VERSION = 1
# `network/backup` is a job on the hub (the NCP's export).
BACKUP_TIMEOUT = 120.0
# Requests that stage devices, and the last one, which runs the restore.
RESTORE_STAGE_TIMEOUT = 30.0
RESTORE_TIMEOUT = 300.0
# Devices per `network/restore` request (as the hub's web UI).
RESTORE_BATCH = 8
# After a change, the rest of a burst (an interview, an import) first.
CHANGE_DELAY = 120.0
FIRST_CHECK = 300.0
CHECK_EVERY = timedelta(hours=1)
# A scheduled backup a little early rather than an interval late.
CHECK_SLACK = timedelta(minutes=10)
# `network_updated` reasons after which a backup holds something else.
CHANGE_REASONS = frozenset(
    {"channel_changed", "restored", "imported", "formed", "registry_adopted", "registry_cleared"}
)
# Backups the integration took of the running network (`replaced`: one the
# hub returned of the network a restore replaced).
OWN_REASONS = frozenset(
    {
        "manual",
        "scheduled",
        "change",
        "before_restore",
        "before_hub_update",
        "before_ncp_update",
    }
)
# Backups taken over and over: pruned before the others.
ROTATING_REASONS = frozenset({"scheduled", "change"})
# A radio that runs or stores a network: `network/restore` needs `force`.
NETWORK_STATES = frozenset({"up", "formed_down"})
# Files the integration wrote (only these are pruned).
_FILE_NAME = re.compile(r"^\d{8}T\d{6}Z_([a-z_]+?)(-\d+)?\.json$")
# A backup directory: a config entry ID.
_ENTRY_ID = re.compile(r"^[0-9A-Za-z_-]{1,64}$")
# Any file of a backup directory (no directory part, not hidden).
_FILE_NAME_ANY = re.compile(r"^[^./\\\x00][^/\\\x00]*$")
# Read-only requests whose results go into `hub_data`.
_HUB_DATA_REQUESTS: tuple[tuple[str, str, dict[str, Any]], ...] = (
    ("time", "hub/time", {}),
    ("reporting_defaults", "reporting/defaults/get", {}),
    ("user_definitions", "definitions/list", {"source": "user"}),
)


def network_of(doc: Any) -> dict[str, Any] | None:
    """The OCB network backup in a file: one of ours, or a plain OCB file."""
    if not isinstance(doc, dict):
        return None
    if doc.get("format") == FORMAT:
        net = doc.get("network")
        return net if isinstance(net, dict) else None
    if isinstance(doc.get("metadata"), dict) and "network_key" in doc:
        return doc
    return None


def complete(net: dict[str, Any]) -> bool:
    """A backup with the network key, which can be restored."""
    key = net.get("network_key")
    internal = (net.get("metadata") or {}).get("internal") or {}
    return (
        isinstance(key, dict)
        and bool(key.get("key"))
        and not (isinstance(internal, dict) and internal.get("incomplete"))
    )


def summary(name: str, doc: dict[str, Any], size: int, mtime: float) -> dict[str, Any] | None:
    """What a backup file holds, without its keys."""
    net = network_of(doc)
    if net is None:
        return None
    created = doc.get("created") if doc.get("format") == FORMAT else None
    if not isinstance(created, str) or dt_util.parse_datetime(created) is None:
        created = dt_util.utc_from_timestamp(mtime).isoformat()
    devices = net.get("devices")
    return {
        "file": name,
        "created": created,
        "reason": doc.get("reason") if doc.get("format") == FORMAT else "imported",
        "size": size,
        "pan_id": net.get("pan_id"),
        "extended_pan_id": net.get("extended_pan_id"),
        "channel": net.get("channel"),
        "coordinator_ieee": net.get("coordinator_ieee"),
        "devices": len(devices) if isinstance(devices, list) else 0,
        "complete": complete(net),
    }


def _scan(directory: str) -> list[dict[str, Any]]:
    """The backups in `directory`, newest first."""
    try:
        names = os.listdir(directory)
    except FileNotFoundError:
        return []
    found = []
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(directory, name)
        try:
            with open(path, "rb") as f:
                raw = f.read()
            doc = json.loads(raw)
            mtime = os.path.getmtime(path)
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict) and (s := summary(name, doc, len(raw), mtime)) is not None:
            found.append(s)
    found.sort(key=lambda s: (s["created"], s["file"]), reverse=True)
    return found


def _order(name: str) -> tuple[str, int]:
    """Our file names in the order they were written: time, then the number of the second."""
    suffix = name[:-5].rpartition("-")[2]
    return name[:16], int(suffix) if suffix.isdigit() else 0


def _reason(name: str) -> str:
    """The reason in one of our file names."""
    m = _FILE_NAME.match(name)
    return m.group(1) if m else ""


def _prune(directory: str, own: list[str], keep: int, protect: set[str]) -> None:
    """Delete our files beyond `keep`, never `protect`.

    Scheduled and change backups go first (a burst of changes must not
    rotate out the backup before a restore or an update), then the others,
    oldest first in each.
    """
    excess = len(own) - max(keep, 1)
    if excess <= 0:
        return
    candidates = sorted(
        (n for n in own if n not in protect),
        key=lambda n: (_reason(n) not in ROTATING_REASONS, _order(n)),
    )
    for old in candidates[:excess]:
        with contextlib.suppress(OSError):
            os.remove(os.path.join(directory, old))


def _write(
    directory: str,
    stamp: str,
    reason: str,
    doc: dict[str, Any],
    keep: int,
    protect: frozenset[str] = frozenset(),
) -> str:
    """Write `doc` (mode 0600) under a new name; prune (never `protect`); returns the name."""
    os.makedirs(directory, mode=0o700, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(directory, 0o700)
    own = [n for n in os.listdir(directory) if _FILE_NAME.match(n)]
    same = [_order(n)[1] for n in own if n[:16] == stamp]
    name = f"{stamp}_{reason}-{max(same) + 1}.json" if same else f"{stamp}_{reason}.json"
    path = os.path.join(directory, name)
    tmp = f"{path}.tmp"
    data = json.dumps(doc, indent=1).encode()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise

    _prune(directory, [*own, name], keep, {name, *protect})
    return name


def _read(path: str) -> Any:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _read_backup(path: str, directory: str) -> tuple[Any, str | None]:
    """A backup file's JSON, and its name when it is one of `directory`'s."""
    doc = _read(path)
    real = os.path.realpath(path)
    same = os.path.dirname(real) == os.path.realpath(directory)
    return doc, os.path.basename(real) if same else None


def _hex(value: Any) -> str | None:
    """A hex identifier compared without case and colons."""
    return value.replace(":", "").lower() if isinstance(value, str) else None


def backups_root(hass: HomeAssistant) -> str:
    """The directory of every hub's backup directory (`<entry id>/`)."""
    return hass.config.path(".storage", f"{DOMAIN}_backups")


def _plain_name(name: str) -> bool:
    """A file name without a directory part."""
    return (
        name not in ("", ".", "..")
        and os.path.basename(name) == name
        and "\\" not in name
        and "\0" not in name
    )


def in_root_name(file: str) -> bool:
    """`file` names a stored backup: `<file>` or `<entry id>/<file>`."""
    if _plain_name(file):
        return True
    folder, sep, name = file.partition("/")
    return bool(sep) and bool(_ENTRY_ID.match(folder)) and _plain_name(name)


def _inside(root: str, path: str) -> bool:
    """`path` (symbolic links resolved) is under `root`."""
    real_root = os.path.realpath(root)
    return os.path.commonpath([real_root, os.path.realpath(path)]) == real_root


def _locate(root: str, entry_id: str, file: str, live: frozenset[str] = frozenset()) -> str:
    """The path of a stored backup.

    `<entry id>/<file>`, or `<file>` of this hub's, else of the one removed
    hub (not in `live`) that has it: another current hub's file only by
    `<entry id>/<file>`.
    """
    folder, sep, name = file.partition("/")
    if sep:
        path = os.path.join(root, folder, name)
    else:
        path = os.path.join(root, entry_id, file)
        if not os.path.exists(path):
            try:
                folders = sorted(os.listdir(root))
            except FileNotFoundError:
                folders = []
            found = [
                d
                for d in folders
                if d != entry_id
                and d not in live
                and _ENTRY_ID.match(d)
                and os.path.isfile(os.path.join(root, d, file))
            ]
            if len(found) > 1:
                raise ServiceValidationError(
                    f"{file} is in the backups of several hubs: give one of "
                    + ", ".join(f"{d}/{file}" for d in found)
                )
            if found:
                path = os.path.join(root, found[0], file)
    if not _inside(root, path):
        raise ServiceValidationError(f"{file} is not in the hubs' backups")
    return path


def _scan_root(root: str) -> dict[str, list[dict[str, Any]]]:
    """Every backup directory's backups: entry ID → summaries, newest first."""
    try:
        folders = sorted(os.listdir(root))
    except FileNotFoundError:
        return {}
    return {
        d: _scan(os.path.join(root, d))
        for d in folders
        if _ENTRY_ID.match(d) and os.path.isdir(os.path.join(root, d))
    }


def _delete(root: str, entry_id: str, file: str | None) -> list[str]:
    """Delete one stored backup, or a whole backup directory; the files deleted."""
    directory = os.path.join(root, entry_id)
    if not os.path.isdir(directory) or not _inside(root, directory):
        raise ServiceValidationError(f"no backups of {entry_id}")
    if file is not None:
        path = os.path.join(directory, file)
        if not os.path.isfile(path) or not _inside(root, path):
            raise ServiceValidationError(f"no backup {entry_id}/{file}")
        os.remove(path)
        return [file]
    names = sorted(os.listdir(directory))
    shutil.rmtree(directory)
    return names


class BackupManager:
    """The backups of one hub."""

    def __init__(self, hass: HomeAssistant, hub: ZigbeeRsHub) -> None:
        """Backups of `hub`, in its own directory."""
        self.hass = hass
        self.hub = hub
        self.root = backups_root(hass)
        self.directory = os.path.join(self.root, hub.entry.entry_id)
        # Summaries, newest first.
        self.backups: list[dict[str, Any]] = []
        # Backups of removed entries (`<entry id>/<file>`), newest first.
        self.orphaned: list[str] = []
        self.last_attempt: datetime | None = None
        self.last_error: str | None = None
        self._lock = asyncio.Lock()
        self._listeners: list[Callable[[], None]] = []
        # The network changed since the last backup.
        self._dirty = False
        self._change_timer: CALLBACK_TYPE | None = None
        self._warned: str | None = None

    # Options (read at every use: no reload needed).

    @property
    def interval(self) -> timedelta | None:
        """Time between scheduled backups, `None` without them."""
        hours = self.hub.entry.options.get(CONF_BACKUP_INTERVAL, BACKUP_INTERVAL_DEFAULT)
        return timedelta(hours=hours) if hours else None

    @property
    def keep(self) -> int:
        """How many backup files are kept."""
        return int(self.hub.entry.options.get(CONF_BACKUP_KEEP, BACKUP_KEEP_DEFAULT))

    @property
    def on_change(self) -> bool:
        """Back up after the network changed."""
        return bool(self.hub.entry.options.get(CONF_BACKUP_ON_CHANGE, True))

    @property
    def last(self) -> dict[str, Any] | None:
        """The newest backup the integration took of the running network."""
        return next((b for b in self.backups if b["reason"] in OWN_REASONS), None)

    # Listeners.

    @callback
    def add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        """`cb` runs after every backup attempt."""
        self._listeners.append(cb)
        return lambda: self._listeners.remove(cb)

    @callback
    def _notify(self) -> None:
        for cb in list(self._listeners):
            cb()

    # Schedule.

    async def async_load(self) -> None:
        """Read the summaries of the stored backups, and find those of removed entries."""
        found = await self.hass.async_add_executor_job(_scan_root, self.root)
        self.backups = found.get(self.hub.entry.entry_id, [])
        entries = {e.entry_id for e in self.hass.config_entries.async_entries(DOMAIN)}
        orphaned = [
            (b["created"], f"{entry_id}/{b['file']}")
            for entry_id, backups in found.items()
            if entry_id not in entries
            for b in backups
        ]
        self.orphaned = [name for _, name in sorted(orphaned, reverse=True)]

    async def async_reload(self) -> None:
        """Read the stored backups again (a directory changed) and tell the listeners."""
        await self.async_load()
        self._notify()

    @callback
    def async_start(self) -> list[CALLBACK_TYPE]:
        """The checks and the change listener; returns the cancellers."""
        return [
            async_call_later(self.hass, FIRST_CHECK, self._check),
            async_track_time_interval(self.hass, self._check, CHECK_EVERY),
            self.hub.add_topic_listener(self._on_event),
            self._cancel_change_timer,
        ]

    @callback
    def _cancel_change_timer(self) -> None:
        if self._change_timer is not None:
            self._change_timer()
            self._change_timer = None

    @callback
    def _on_event(self, event: dict[str, Any]) -> None:
        topic = event.get("topic")
        if topic in ("device_added", "device_removed") or (
            topic == "network_updated" and event.get("reason") in CHANGE_REASONS
        ):
            self._changed()

    @callback
    def _changed(self) -> None:
        if not self.on_change:
            return
        self._dirty = True
        if self._change_timer is None:
            self._change_timer = async_call_later(self.hass, CHANGE_DELAY, self._change_due)

    @callback
    def _change_due(self, _now: datetime) -> None:
        self._change_timer = None
        self._start("change")

    @callback
    def _check(self, _now: datetime | None = None) -> None:
        if self._dirty and self.on_change and self._change_timer is None:
            self._start("change")
            return
        if (interval := self.interval) is None:
            return
        last = self.last
        created = dt_util.parse_datetime(last["created"]) if last else None
        if created is None or dt_util.utcnow() - created >= interval - CHECK_SLACK:
            self._start("scheduled")

    @callback
    def _start(self, reason: str) -> None:
        if self._lock.locked():
            return
        self.hub.entry.async_create_background_task(
            self.hass, self._automatic(reason), f"{DOMAIN} {reason} backup"
        )

    async def _automatic(self, reason: str) -> None:
        if not self.hub.connected or self.hub.network.get("state") not in (None, "up"):
            # No network to back up (or not up: the NCP exports only then).
            return
        try:
            await self.async_backup(reason)
        except HomeAssistantError as err:
            if str(err) != self._warned:
                _LOGGER.warning("Backup of the zigbee-rs hub at %s failed: %s", self.hub.url, err)
            self._warned = str(err)
        else:
            self._warned = None

    # Backup.

    async def async_backup(self, reason: str) -> dict[str, Any]:
        """Take a backup (`network/backup` with keys) and keep it; its summary."""
        async with self._lock:
            return await self._backup(reason)

    async def _backup(self, reason: str, protect: frozenset[str] = frozenset()) -> dict[str, Any]:
        hub = self.hub
        self.last_attempt = dt_util.utcnow()
        was_dirty, self._dirty = self._dirty, False
        try:
            client = hub.client
            if client is None or not hub.connected:
                raise HomeAssistantError(f"zigbee-rs hub at {hub.url} is not connected")
            try:
                ocb = await client.request("network/backup", timeout=BACKUP_TIMEOUT, keys=True)
            except HubError as err:
                raise HomeAssistantError(f"network/backup failed: {err}") from err
            if not isinstance(ocb, dict) or not complete(ocb):
                raise HomeAssistantError(
                    "the hub's backup has no network key (the NCP's key export is locked): "
                    "not kept, it could not be restored"
                )
            saved = await self._store(ocb, reason, await self._hub_data(), protect)
        except HomeAssistantError as err:
            self._dirty = self._dirty or was_dirty
            self.last_error = str(err)
            self._notify()
            raise
        self.last_error = None
        _LOGGER.debug("Backup of %s kept: %s", hub.url, saved["file"])
        self._notify()
        return saved

    async def _hub_data(self) -> dict[str, Any]:
        """The hub's other data, read from the API (not restorable through it)."""
        hub = self.hub
        data: dict[str, Any] = {
            "info": hub.info,
            "devices": list(hub.devices.values()),
            "automations": list(hub.automations.values()),
            "ota_settings": hub.ota_settings,
        }
        for key, req_type, params in _HUB_DATA_REQUESTS:
            if hub.client is None:
                break
            try:
                data[key] = await hub.client.request(req_type, **params)
            except HubError as err:
                _LOGGER.debug("%s for the backup: %s", req_type, err)
        return data

    def _identity(self) -> dict[str, Any]:
        hub = self.hub
        return {
            "entry_id": hub.entry.entry_id,
            "title": hub.entry.title,
            "name": hub.info.get("name"),
            "api_version": hub.info.get("api_version"),
            "coordinator_ieee": hub.coordinator_ieee,
            "ncp": hub.network.get("ncp"),
        }

    async def _store(
        self,
        ocb: dict[str, Any],
        reason: str,
        hub_data: dict[str, Any] | None = None,
        protect: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        """Write a backup file (pruning never deletes `protect`); its summary."""
        now = dt_util.utcnow()
        doc: dict[str, Any] = {
            "format": FORMAT,
            "version": FORMAT_VERSION,
            "created": now.isoformat(),
            "reason": reason,
            "hub": self._identity(),
            "network": ocb,
        }
        if hub_data is not None:
            doc["hub_data"] = hub_data
        try:
            name = await self.hass.async_add_executor_job(
                _write,
                self.directory,
                now.strftime("%Y%m%dT%H%M%SZ"),
                reason,
                doc,
                self.keep,
                protect,
            )
            self.backups = await self.hass.async_add_executor_job(_scan, self.directory)
        except (OSError, TypeError, ValueError) as err:
            raise HomeAssistantError(f"cannot write the backup to {self.directory}: {err}") from err
        found = next((b for b in self.backups if b["file"] == name), None)
        return found or {"file": name, "created": doc["created"], "reason": reason}

    # Restore.

    async def async_path_of(self, file: str) -> str:
        """A stored backup or a path Home Assistant may read.

        Stored backups: `<file>` of this hub's (else of the one other hub's
        directory that has it), or `<entry id>/<file>` of any hub's, also of
        a removed entry.
        """
        if in_root_name(file):
            live = frozenset(e.entry_id for e in self.hass.config_entries.async_entries(DOMAIN))
            return await self.hass.async_add_executor_job(
                _locate, self.root, self.hub.entry.entry_id, file, live
            )
        if not self.hass.config.is_allowed_path(file):
            raise ServiceValidationError(
                f"{file} is outside the directories Home Assistant may read "
                "(allowlist_external_dirs); give a file of the hubs' backups instead "
                "(<file> or <entry id>/<file>, zigbee_rs_hub.list_backups)"
            )
        return file

    async def async_restore(
        self,
        file: str,
        *,
        force: bool = False,
        confirm: bool = False,
        confirm_ieee_write_once: bool = False,
        allow_ieee_change: bool = True,
        skip_backup: bool = False,
        allow_running_network: bool = False,
        confirm_fewer_keys: bool = False,
    ) -> dict[str, Any]:
        """Put a backup's network onto the hub's NCP (`network/restore`)."""
        path = await self.async_path_of(file)
        try:
            doc, own_name = await self.hass.async_add_executor_job(
                _read_backup, path, self.directory
            )
        except FileNotFoundError as err:
            raise ServiceValidationError(f"no backup {file}") from err
        except (OSError, ValueError) as err:
            raise ServiceValidationError(f"cannot read {file}: {err}") from err
        net = network_of(doc)
        if net is None:
            raise ServiceValidationError(
                f"{file} is not a network backup (Open ZigBee Coordinator Backup)"
            )
        if not complete(net):
            raise ServiceValidationError(f"{file} has no network key: it cannot be restored")
        hub = self.hub
        if not allow_running_network and (other := self._runs_elsewhere(net, path)):
            raise ServiceValidationError(
                f"{file} is the network of {other}: restoring it here would run two "
                "coordinators of one network. Stop that hub (or move its network away) "
                "first, then set allow_running_network"
            )
        state = hub.network.get("state")
        if not force and state in NETWORK_STATES:
            # The hub refuses as well, but only after the backup below.
            raise ServiceValidationError(
                f"the hub's radio {'runs' if state == 'up' else 'stores'} a network: "
                "set force to replace it with the backup's (the running network is "
                "backed up first unless skip_backup)"
            )
        # The file read here is never pruned by the backups the restore keeps.
        protect = frozenset({own_name} if own_name else ())
        async with self._lock:
            if not skip_backup and hub.connected and hub.network.get("state") == "up":
                # The running network first: a restore replaces it.
                await self._backup("before_restore", protect)
            client = hub.client
            if client is None or not hub.connected:
                raise HomeAssistantError(f"zigbee-rs hub at {hub.url} is not connected")
            devices = [d for d in net.get("devices") or [] if isinstance(d, dict)]
            flags: dict[str, Any] = {
                k: True
                for k, v in (
                    ("force", force),
                    ("confirm", confirm),
                    ("confirm_ieee_write_once", confirm_ieee_write_once),
                    ("skip_backup", skip_backup),
                )
                if v
            }
            if not allow_ieee_change:
                flags["allow_ieee_change"] = False
            flags |= link_keys.options(hub.info.get("api_version"), confirm_fewer_keys)
            last = len(devices) <= RESTORE_BATCH
            try:
                result = await client.request(
                    "network/restore",
                    timeout=RESTORE_TIMEOUT if last else RESTORE_STAGE_TIMEOUT,
                    backup={**net, "devices": devices[:RESTORE_BATCH]},
                    more=not last,
                    **flags,
                )
                for at in range(RESTORE_BATCH, len(devices), RESTORE_BATCH):
                    last = at + RESTORE_BATCH >= len(devices)
                    result = await client.request(
                        "network/restore",
                        timeout=RESTORE_TIMEOUT if last else RESTORE_STAGE_TIMEOUT,
                        devices=devices[at : at + RESTORE_BATCH],
                        more=not last,
                    )
            except HubApiError as err:
                # Failed after the leave: the hub answers the replaced
                # network's backup, or its summary, with the error. Never
                # lose its keys.
                if await self._keep_replaced(err.backup, err.previous_backup, protect):
                    self._notify()
                if (asked := link_keys.refusal(err)) is not None:
                    raise asked from err
                raise HomeAssistantError(f"network/restore failed: {err}") from err
            except HubError as err:
                raise HomeAssistantError(f"network/restore failed: {err}") from err
            if not isinstance(result, dict):
                result = {}
            kept = await self._keep_replaced(
                result.get("backup"), result.get("previous_backup"), protect
            )
            self._notify()
        await hub.async_refresh_network()
        _LOGGER.info("Network restored on %s from %s", hub.url, file)
        return {**{k: v for k, v in result.items() if k != "backup"}, "replaced_backup": kept}

    async def _keep_replaced(
        self, backup: Any, previous: Any, protect: frozenset[str]
    ) -> str | None:
        """Keep the hub's backup of the network a restore replaced; the file's name.

        Hubs up to 0.4.1 answer the backup itself (`backup`); API 1.4 answers
        a summary without keys (`previous_backup`) whose `kept` names the
        request that returns the file.
        """
        if not isinstance(backup, dict) and isinstance(previous, dict):
            backup = await self._fetch_replaced(previous)
        if not isinstance(backup, dict) or not complete(backup):
            return None
        try:
            return (await self._store(backup, "replaced", protect=protect))["file"]
        except HomeAssistantError as err:
            _LOGGER.warning(
                "The backup of the network the restore on %s replaced was not kept "
                "(the hub keeps it: network/backup/replaced): %s",
                self.hub.url,
                err,
            )
            return None

    def _runs_elsewhere(self, net: dict[str, Any], path: str) -> str | None:
        """Another current hub that owns this backup or runs its network."""
        own = self.hub.entry.entry_id
        root = os.path.realpath(self.root)
        real = os.path.realpath(path)
        folder = None
        if os.path.commonpath([root, real]) == root:
            folder = os.path.relpath(real, root).split(os.sep, 1)[0]
        epid = _hex(net.get("extended_pan_id"))
        ieee = _hex(net.get("coordinator_ieee"))
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.entry_id == own:
                continue
            if entry.entry_id == folder:
                return entry.title
            other = getattr(entry, "runtime_data", None)
            network = getattr(other, "network", None)
            if not isinstance(network, dict) or network.get("state") not in NETWORK_STATES:
                continue
            if epid is not None and _hex(network.get("ext_pan_id")) == epid:
                return entry.title
            if ieee is not None and _hex(getattr(other, "coordinator_ieee", None)) == ieee:
                return entry.title
        return None

    async def _fetch_replaced(self, previous: dict[str, Any]) -> dict[str, Any] | None:
        """The replaced network's backup a `previous_backup` summary names."""
        client = self.hub.client
        if client is None or not self.hub.connected:
            return None
        epid = previous.get("ext_pan_id")
        params: dict[str, Any] = {}
        if previous.get("kept") == "network/backup/last":
            req_type = "network/backup/last"
        else:
            req_type = "network/backup/replaced"
            if isinstance(epid, str):
                params["ext_pan_id"] = epid
        try:
            answer = await client.request(req_type, **params)
        except HubError as err:
            _LOGGER.warning(
                "%s on %s for the replaced network's backup failed: %s", req_type, self.hub.url, err
            )
            return None
        backup = answer.get("backup") if isinstance(answer, dict) else None
        if not isinstance(backup, dict):
            return None
        if isinstance(epid, str) and _hex(backup.get("extended_pan_id")) not in (None, _hex(epid)):
            _LOGGER.warning(
                "%s on %s answered another network than the replaced one", req_type, self.hub.url
            )
            return None
        return backup

    def as_dict(self) -> dict[str, Any]:
        """Diagnostics (no keys)."""
        return {
            "directory": self.directory,
            "interval_h": self.interval.total_seconds() / 3600 if self.interval else None,
            "keep": self.keep,
            "on_change": self.on_change,
            "pending_change": self._dirty,
            "last_attempt": self.last_attempt.isoformat() if self.last_attempt else None,
            "last_error": self.last_error,
            "backups": self.backups,
            "orphaned": self.orphaned,
        }


async def async_reload_all(hass: HomeAssistant) -> None:
    """Read the backups again on every loaded hub (one entry's directory changed)."""
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        await entry.runtime_data.backups.async_reload()


# Services.

BACKUP_NOW_SCHEMA = vol.Schema({vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string})
RESTORE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required("file"): cv.string,
        vol.Optional("force", default=False): cv.boolean,
        vol.Optional("confirm", default=False): cv.boolean,
        vol.Optional("confirm_ieee_write_once", default=False): cv.boolean,
        vol.Optional("confirm_fewer_keys", default=False): cv.boolean,
        vol.Optional("allow_ieee_change", default=True): cv.boolean,
        vol.Optional("skip_backup", default=False): cv.boolean,
        vol.Optional("allow_running_network", default=False): cv.boolean,
    }
)
LIST_SCHEMA = vol.Schema({})
DELETE_SCHEMA = vol.Schema(
    {
        vol.Required("entry_id"): vol.All(cv.string, vol.Match(_ENTRY_ID)),
        vol.Optional("file"): vol.All(cv.string, vol.Match(_FILE_NAME_ANY)),
        vol.Optional("confirm", default=False): cv.boolean,
    }
)


def hubs_of_call(hass: HomeAssistant, call: ServiceCall) -> list[ZigbeeRsHub]:
    """The loaded hubs a call names (`config_entry_id`), all without one."""
    hubs = [e.runtime_data for e in hass.config_entries.async_loaded_entries(DOMAIN)]
    if entry_id := call.data.get(ATTR_CONFIG_ENTRY_ID):
        hubs = [h for h in hubs if h.entry.entry_id == entry_id]
    if not hubs:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_hub")
    return hubs


def hub_of_call(hass: HomeAssistant, call: ServiceCall) -> ZigbeeRsHub:
    """The one hub a call is for."""
    hubs = hubs_of_call(hass, call)
    if len(hubs) > 1:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="one_hub")
    return hubs[0]


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """`backup_now`, `restore_backup`, `list_backups` and `delete_backups`.

    Administrators only: the files hold the keys.
    """

    async def backup_now(call: ServiceCall) -> ServiceResponse:
        taken: dict[str, Any] = {}
        errors = []
        for hub in hubs_of_call(hass, call):
            try:
                taken[hub.entry.entry_id] = await hub.backups.async_backup("manual")
            except HomeAssistantError as err:
                errors.append(f"{hub.entry.title}: {err}")
        if errors:
            raise HomeAssistantError("; ".join(errors))
        return {"backups": taken}

    async def restore_backup(call: ServiceCall) -> ServiceResponse:
        hub = hub_of_call(hass, call)
        data = call.data
        return await hub.backups.async_restore(
            data["file"],
            force=data["force"],
            confirm=data["confirm"],
            confirm_ieee_write_once=data["confirm_ieee_write_once"],
            allow_ieee_change=data["allow_ieee_change"],
            skip_backup=data["skip_backup"],
            allow_running_network=data["allow_running_network"],
            confirm_fewer_keys=data["confirm_fewer_keys"],
        )

    async def list_backups(call: ServiceCall) -> ServiceResponse:
        found = await hass.async_add_executor_job(_scan_root, backups_root(hass))
        entries = {e.entry_id: e for e in hass.config_entries.async_entries(DOMAIN)}
        hubs = []
        for entry_id, backups in found.items():
            entry = entries.get(entry_id)
            hubs.append(
                {
                    "entry_id": entry_id,
                    "title": entry.title if entry is not None else None,
                    "orphaned": entry is None,
                    "backups": [{**b, "path": f"{entry_id}/{b['file']}"} for b in backups],
                }
            )
        # Current hubs first, then those of removed entries; the newest first.
        hubs.sort(key=lambda h: max((b["created"] for b in h["backups"]), default=""), reverse=True)
        hubs.sort(key=lambda h: h["orphaned"])
        return {"directory": backups_root(hass), "hubs": hubs}

    async def delete_backups(call: ServiceCall) -> ServiceResponse:
        data = call.data
        entry_id, file = data["entry_id"], data.get("file")
        if not data["confirm"]:
            raise ServiceValidationError(
                "Deleting backups cannot be undone, and without a backup a lost radio's "
                "network cannot be restored: set confirm."
            )
        try:
            deleted = await hass.async_add_executor_job(_delete, backups_root(hass), entry_id, file)
        except OSError as err:
            raise HomeAssistantError(f"cannot delete the backups of {entry_id}: {err}") from err
        _LOGGER.info("Deleted the backups %s of %s", file or "(all)", entry_id)
        await async_reload_all(hass)
        return {"entry_id": entry_id, "deleted": deleted}

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_LIST_BACKUPS,
        list_backups,
        LIST_SCHEMA,
        SupportsResponse.ONLY,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_DELETE_BACKUPS,
        delete_backups,
        DELETE_SCHEMA,
        SupportsResponse.OPTIONAL,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_BACKUP_NOW,
        backup_now,
        BACKUP_NOW_SCHEMA,
        SupportsResponse.OPTIONAL,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_RESTORE_BACKUP,
        restore_backup,
        RESTORE_SCHEMA,
        SupportsResponse.OPTIONAL,
    )
