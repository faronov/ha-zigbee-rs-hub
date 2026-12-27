"""A fake zigbee-rs hub: the WebSocket JSON API on a local aiohttp server."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
from typing import Any

from aiohttp import WSMsgType, web

from custom_components.zigbee_rs_hub.api import (
    API_ALARM,
    API_LINK_KEY_ROOM,
    API_NETWORK,
    API_NETWORK_LOG,
    API_REMOVAL_WAIT,
    api_has,
)

from .fake_maintenance import FakeMaintenance
from .hub_replay import FIXTURES, Schema

# The hub's API schema (zigbee-rs-hub main, tests/fixtures/hub_api/main):
# every request the integration sends to the fake, and every result of the
# fake the schema describes, must follow it.
SCHEMA = Schema(FIXTURES / "main" / "zrh-api-1.schema.json")

TOKEN = "secret-token"
COORDINATOR_IEEE = "00124b0001020304"

SENSOR_DEV = "zb:00158d0001a2b3c4"
LIGHT_DEV = "zb:0017880100aabbcc"
REMOTE_DEV = "zb:00158d00aabbccdd"

TEMP_UID = f"{SENSOR_DEV}:1:temperature"
OCC_UID = f"{SENSOR_DEV}:1:occupancy"
LQI_UID = f"{SENSOR_DEV}:0:linkquality"
LIGHT_UID = f"{LIGHT_DEV}:11:light"
POB_UID = f"{LIGHT_DEV}:11:power_on_behavior"
ON_LEVEL_UID = f"{LIGHT_DEV}:11:on_level"
IDENTIFY_UID = f"{LIGHT_DEV}:11:identify"
SWITCH_UID = f"{LIGHT_DEV}:12:switch"
ACTION_UID = f"{REMOTE_DEV}:1:action"

CATALOG_DATE = 20261121
CATALOG_SERIAL = 3
BANK = "bank-4m.zdb"
WEB = "zdefc-web.zwb"
SHARD = 0x1A
# Decoded bytes per `catalog/upload_chunk` the hub accepts.
UPLOAD_CHUNK_MAX = 4 * 1024
# The hub's clock now (`last_seen` of the fake's devices).
NOW = 1795098123.4


def sha(data: bytes) -> str:
    """SHA-256 (hex)."""
    return hashlib.sha256(data).hexdigest()


def make_release(
    bank_size: int = 30_000, version: int = 7, generation: int = 5
) -> dict[str, bytes]:
    """Release files; the fake's `manifest.cose` is JSON instead of COSE."""
    bank = bytes(i % 251 for i in range(bank_size))
    web = b"web tools " * 100
    shard = b"shard 1a records"
    manifest = {
        "version": version,
        "catalog_date": CATALOG_DATE,
        "catalog_serial": CATALOG_SERIAL,
        "bank": {"name": BANK, "size": len(bank), "sha256": sha(bank), "generation": generation},
        "web": {"name": WEB, "size": len(web), "sha256": sha(web)},
        "shards": {f"{SHARD:02x}": sha(shard)},
    }
    return {
        "manifest.cose": json.dumps(manifest).encode(),
        BANK: bank,
        WEB: web,
        f"shard-{SHARD:02x}.cbor": shard,
    }


class FakeCatalog:
    """The hub's catalog store and its API (spec 9.3, 14.4), minimal."""

    def __init__(self) -> None:
        """No manifest, no bank, no web tools."""
        self.config = {
            "base_url": "http://127.0.0.1:1/latest",
            "auto_update": False,
            "auto_fetch": False,
        }
        self.manifest: dict[str, Any] | None = None
        self.installed: dict[str, Any] | None = None
        self.web_sha: str | None = None
        self.upload: dict[str, Any] | None = None
        self.missing: list[dict[str, Any]] = []
        self.local = 0
        self.forced: list[bool] = []
        # Close the connection after storing this many more chunks, unanswered.
        self.drop_after_chunks: int | None = None
        # API 1.11: `catalog/mode/get` (None: a hub before 1.11), the hub's
        # own download (`sync`), stale shards, `catalog/update` requests.
        self.mode: dict[str, Any] | None = None
        self.sync: dict[str, Any] | None = None
        self.stale: list[int] = []
        self.updates = 0

    def install(self, release: dict[str, bytes]) -> None:
        """As if `release` had been installed completely."""
        self.manifest = json.loads(release["manifest.cose"])
        bank = self.manifest["bank"]
        self.installed = self._installed(bank)
        self.web_sha = self.manifest["web"]["sha256"]

    def _installed(self, bank: dict[str, Any]) -> dict[str, Any]:
        assert self.manifest is not None
        return {
            "generation": bank["generation"],
            "catalog_date": self.manifest["catalog_date"],
            "catalog_serial": self.manifest["catalog_serial"],
            "definitions": 12,
            "kid": "47bad820d263b77e",
            "size": bank["size"],
        }

    def wants(self) -> dict[str, Any] | None:
        """What the installed manifest offers that the hub lacks."""
        if self.manifest is None:
            return None
        bank = self.manifest["bank"]
        web = self.manifest["web"]

        def asset(a: dict[str, Any]) -> dict[str, Any]:
            return {k: a[k] for k in ("name", "size", "sha256")}

        newer = self.installed is None or bank["generation"] > self.installed["generation"]
        return {
            "bank": asset(bank) if newer else None,
            "web": asset(web) if web["sha256"] != self.web_sha else None,
        }

    def status(self) -> dict[str, Any]:
        """`catalog/status`."""
        m = self.manifest
        return {
            "installed": copy.deepcopy(self.installed),
            "active_slot": "a" if self.installed else None,
            "manifest": None
            if m is None
            else {
                "version": m["version"],
                "catalog_date": m["catalog_date"],
                "catalog_serial": m["catalog_serial"],
                "source": "zhc 25.0.0",
            },
            "wants": self.wants(),
            "missing": copy.deepcopy(self.missing),
            "upload": None
            if self.upload is None
            else {"target": self.upload["target"], "written": len(self.upload["data"])},
            "web_tools": {"installed": self.web_sha is not None},
            "local": {"definitions": self.local, "used": 0, "size": 65536},
            "slot_size": 262144,
            "config": dict(self.config),
            "warnings": [],
            **(
                {}
                if self.mode is None
                else {
                    "mode": dict(self.mode),
                    "sync": dict(self.sync or {"self_fetch": False}),
                    "stale": list(self.stale),
                }
            ),
        }

    def chunk(self, req: dict[str, Any]) -> tuple[str | None, Any]:
        """`catalog/upload_chunk`: (error, result)."""
        data = base64.b64decode(req["data"])
        if len(data) > UPLOAD_CHUNK_MAX:
            return "invalid_value", f"chunks are at most {UPLOAD_CHUNK_MAX} bytes"
        if req["offset"] == 0:
            self.upload = {"target": req["target"], "data": bytearray(), "size": req.get("size")}
        up = self.upload
        if up is None or up["target"] != req["target"]:
            return "invalid_value", f"no {req['target']} upload in progress"
        if req["offset"] != len(up["data"]):
            return "invalid_value", f"expected offset {len(up['data'])}"
        up["data"] += data
        return None, {"written": len(up["data"])}

    def commit(self, req: dict[str, Any]) -> tuple[str | None, Any, dict[str, Any] | None]:
        """`catalog/commit`: (error, result, event)."""
        up = self.upload
        target = req["target"]
        if up is None or up["target"] != target:
            return "invalid_value", f"no {target} upload in progress", None
        self.upload = None
        data = bytes(up["data"])
        if target == "manifest":
            try:
                m = json.loads(data)
            except ValueError:
                return "verification_failed", "manifest: signature", None
            if self.manifest is not None and m["version"] < self.manifest["version"]:
                return "verification_failed", "older manifest", None
            self.manifest = m
            r = {k: m[k] for k in ("version", "catalog_date", "catalog_serial")}
            r["wants"] = self.wants()
            return None, r, {"topic": "catalog_manifest", **r}
        if self.manifest is None:
            return "verification_failed", "no manifest", None
        if target == "bank":
            bank = self.manifest["bank"]
            if sha(data) != bank["sha256"]:
                return "verification_failed", "bank: SHA-256", None
            self.forced.append(bool(req.get("force")))
            self.installed = self._installed(bank)
            r = {
                "sha256": sha(data),
                "generation": bank["generation"],
                "definitions": 12,
                "devices": [],
            }
            return None, r, {"topic": "catalog_updated", **r}
        if target == "web":
            if sha(data) != self.manifest["web"]["sha256"]:
                return "verification_failed", "web: SHA-256", None
            self.web_sha = sha(data)
            r = {"size": len(data), "files": 3}
            return None, r, {"topic": "web_tools_updated", **r}
        n = req.get("shard")
        if not isinstance(n, int) or self.manifest["shards"].get(f"{n:02x}") != sha(data):
            return "verification_failed", f"shard {n}: SHA-256", None
        devices = [m["device"] for m in self.missing if n in m["shards"]]
        self.missing = [m for m in self.missing if n not in m["shards"]]
        self.stale = [s for s in self.stale if s != n]
        self.local += len(devices)
        r = {"definitions": [f"def-{d}" for d in devices], "skipped": [], "devices": devices}
        return None, r, {"topic": "definition_fetched", **r}


def device(dev_id: str, manufacturer: str, model: str, **extra: Any) -> dict[str, Any]:
    """A device record (spec 4.1)."""
    rec = {
        "id": dev_id,
        "ieee": dev_id[3:],
        "src_id": None,
        "manufacturer": manufacturer,
        "model": model,
        "model_id": model,
        "sw_version": "1.2.3",
        "hw_version": 1,
        "name": model,
        "via": "hub",
        "power": "battery",
        "available": True,
        "last_seen": 1795098123.4,
        "lqi": 200,
        "rssi": -60,
        "warnings": [],
        "interview": "complete",
        "disabled": False,
        "definition": [],
    }
    rec.update(extra)
    return rec


def entity(uid: str, platform: str, **extra: Any) -> dict[str, Any]:
    """An entity record (spec 4.2)."""
    dev, ep, key = uid.rsplit(":", 2)
    rec = {
        "uid": uid,
        "device": dev,
        "endpoint": int(ep),
        "key": key,
        "platform": platform,
        "device_class": None,
        "unit": None,
        "state_class": None,
        "category": None,
        "enabled_default": True,
        "name": None,
        "translation_key": None,
        "precision": None,
        "capabilities": {},
        "source": "generic",
        "orphaned": False,
    }
    rec.update(extra)
    return rec


def state(uid: str, value: Any, **attributes: Any) -> dict[str, Any]:
    """A state message (spec 4.5)."""
    return {
        "uid": uid,
        "state": value,
        "attributes": attributes,
        "available": True,
        "last_changed": 1795098123.4,
        "last_reported": 1795098123.4,
    }


def default_model() -> tuple[dict, dict, dict]:
    """Devices, entities and states of the fake network."""
    devices = {
        SENSOR_DEV: device(SENSOR_DEV, "LUMI", "Motion sensor"),
        LIGHT_DEV: device(LIGHT_DEV, "ACME", "Dimmer", power="mains"),
        REMOTE_DEV: device(REMOTE_DEV, "IKEA", "Remote"),
    }
    entities = {
        e["uid"]: e
        for e in [
            entity(
                TEMP_UID,
                "sensor",
                device_class="temperature",
                unit="°C",
                state_class="measurement",
                precision=1,
                capabilities={"suggested_display_precision": 1},
            ),
            entity(OCC_UID, "binary_sensor", device_class="occupancy"),
            entity(
                LQI_UID,
                "sensor",
                category="diagnostic",
                enabled_default=False,
                translation_key="linkquality",
                state_class="measurement",
            ),
            entity(
                LIGHT_UID,
                "light",
                translation_key="light",
                capabilities={
                    "supported_color_modes": ["brightness"],
                    "supported_features": ["transition"],
                },
            ),
            entity(
                POB_UID,
                "select",
                category="config",
                translation_key="power_on_behavior",
                capabilities={"options": ["off", "on", "toggle", "previous"]},
            ),
            entity(
                ON_LEVEL_UID,
                "number",
                category="config",
                translation_key="on_level",
                capabilities={
                    "native_min_value": 1,
                    "native_max_value": 254,
                    "native_step": 1,
                    "mode": "slider",
                },
            ),
            entity(IDENTIFY_UID, "button", device_class="identify", category="diagnostic"),
            entity(SWITCH_UID, "switch", name="switch right", translation_key=None),
            entity(
                ACTION_UID,
                "event",
                device_class="button",
                translation_key="action",
                capabilities={"event_types": ["on", "off", "brightness_up"]},
            ),
        ]
    }
    states = {
        s["uid"]: s
        for s in [
            state(TEMP_UID, 21.4),
            state(OCC_UID, False),
            state(LQI_UID, 200),
            state(LIGHT_UID, "on", brightness=128, color_mode="brightness"),
            state(POB_UID, "previous"),
            state(ON_LEVEL_UID, 254),
            state(IDENTIFY_UID, None),
            state(SWITCH_UID, True),
            state(ACTION_UID, None),
        ]
    }
    return devices, entities, states


class FakeAlarm:
    """The hub's alarm panel (hub-devices `hub::ace`), its delays not timed."""

    STATES = ("disarmed", "armed_home", "armed_night", "armed_away", "pending", "triggered")

    def __init__(self) -> None:
        """Off, without a code."""
        self.code = ""
        # Hubs after 0.7.3 refuse arming in alarm or its entry delay (not
        # ready); 0.7.3 armed (False).
        self.refuses_not_ready = True
        self.panel: dict[str, Any] = {
            "enabled": False,
            "state": "disarmed",
            "alarm": "none",
            "seconds_remaining": 0,
            "arm_requires_code": False,
            "exit_delay_s": 0,
            "entry_delay_s": 0,
        }

    def enable(self, code: str = "1234", **settings: Any) -> None:
        """On, with `code` (as after `alarm/config`)."""
        self.code = code
        self.panel.update(enabled=True, **settings)

    def record(self) -> dict[str, Any]:
        """`alarm/get`: never the code."""
        return {**self.panel, "code_set": bool(self.code)}

    def answer(self, req: dict[str, Any]) -> tuple[str | None, Any]:
        """`alarm/*`: (error, result)."""
        kind = req["type"]
        p = self.panel
        if kind == "alarm/config":
            # As the hub: all or nothing.
            p, code = dict(p), self.code
            if "code" in req:
                if req["code"] is None:
                    code = ""
                    p["enabled"] = False
                elif not 1 <= len(req["code"]) <= 16:
                    return "invalid_format", "code: 1 to 16 characters, or null"
                else:
                    code = req["code"]
            for k in ("arm_requires_code", "exit_delay_s", "entry_delay_s", "enabled"):
                if req.get(k) is not None:
                    p[k] = req[k]
            if p["enabled"] and not code:
                return "invalid_state", "the panel needs a code before it is enabled"
            if self.panel["enabled"] and not p["enabled"]:
                # Disabled: keypads stop showing an armed panel.
                p.update(state="disarmed", seconds_remaining=0, alarm="none")
            self.panel, self.code = p, code
        elif kind == "alarm/set":
            if not p["enabled"]:
                return "invalid_state", "the alarm panel is not enabled (alarm/config)"
            if req.get("code") is not None and req["code"] != self.code:
                return "invalid_code", "wrong code"
            state = req["state"]
            if state not in self.STATES:
                return "invalid_format", "state: disarmed, armed_home, …"
            if (
                self.refuses_not_ready
                and state.startswith("armed")
                and p["state"] in ("pending", "triggered")
            ):
                return (
                    "invalid_state",
                    "not ready to arm: the panel is in alarm or its entry delay (disarm it first)",
                )
            if state.startswith("armed") and p["exit_delay_s"] and p["state"] != state:
                p.update(state="arming", seconds_remaining=p["exit_delay_s"], alarm="none")
            elif state == "pending" and p["entry_delay_s"]:
                p.update(state="pending", seconds_remaining=p["entry_delay_s"], alarm="none")
            elif state in ("pending", "triggered"):
                p.update(state="triggered", seconds_remaining=0, alarm="burglar")
            else:
                p.update(state=state, seconds_remaining=0, alarm="none")
        elif kind != "alarm/get":
            return "invalid_format", f"unknown variant `{kind}`"
        return None, self.record()


class FakeHub:
    """The hub side of the API, scriptable from tests."""

    def __init__(self) -> None:
        """An empty-handed fake with the default network."""
        self.token = TOKEN
        self.name = "zigbee-rs-hub 0.2.4"
        self.version: str | None = None  # `hub/info` `version` (API 1.20)
        self.hub_info = True
        self.ncp_info: dict[str, Any] = {"ncp_board": "esp32h2", "ncp_product": "zigbee-rs NCP"}
        # `hub/info` `coordinator_ieee`; None: the radio is not up yet (the
        # hub leaves the key out).
        self.coordinator_ieee: str | None = COORDINATOR_IEEE
        self.api_version = "1.1"
        # API 1.12, the link button (`auth_required` `link`); None: none.
        # `link_answer`: `granted` (the token once `hub/link/start` waited),
        # an error code, or `silent` (never answers).
        self.link: dict[str, Any] | None = None
        self.link_answer = "granted"
        self.permit_join_cap = 254
        self.network = {
            "state": "up",
            "session": "ready",
            "ownership": "owned",
            "permit_join_s": 0,
            "pan_id": 11068,
            "ext_pan_id": "f0e1d2c3b4a59687",
            "channel": 17,
            "nwk_update_id": 2,
            "tx_power": 127,
            "ncp": {"fw": "0.1.0", "board": "esp-thread-br-zigbee-gw", "product": "zigbee-rs-ncp"},
            # The hub's clock: seconds since boot (not synchronised).
            "time": 4098.5,
        }
        # OTA server records by device (`ota/*`, `ota` topic); None: a hub
        # without the OTA server.
        self.ota: dict[str, dict[str, Any]] | None = None
        # The OTA index the hub names (served here at /index.json) and its
        # files (/files/<name>); uploads received: upload id → bytes.
        self.ota_index: list[dict[str, Any]] | None = None
        self.files: dict[str, bytes] = {}
        self.uploads: dict[int, bytearray] = {}
        self.images: list[dict[str, Any]] = []
        # A hub without an image store: streams only.
        self.ota_store = True
        self.streamed: dict[tuple[int, int], bytes] = {}
        # Answer only the first hub/info of a connection (a hung hub).
        self.hang_after_connect = False
        # `None`: a hub without the catalog API.
        self.catalog: FakeCatalog | None = None
        # `None`: a hub without local automations (before API 1.3).
        self.automations: dict[str, dict[str, Any]] | None = None
        # `hub/time` (API 1.3); `None`: a hub without it. `time_names`
        # False: a hub before `tz_name` (neither kept nor reported).
        self.time: dict[str, Any] | None = {"tz": "UTC0", "tz_name": None}
        self.time_names = True
        self.devices, self.entities, self.states = default_model()
        self.requests: list[dict[str, Any]] = []
        # Requests and results that do not follow the hub's API schema (`stop`
        # fails on them).
        self.schema_problems: list[str] = []
        self.import_stage: dict[str, Any] = {}
        # `stored` of the next apply's result (a registry that is not writable).
        self.import_stored = True
        # API 1.19: (link keys the radio keeps, None: it does not say; devices of
        # the backup; whether an update of the radio helps); None: all have room.
        self.key_room: tuple[int | None, int, bool] | None = None
        self.command_errors: dict[str, dict[str, str]] = {}
        # API 1.6 `devices/remove` per device: `confirm` (default),
        # `sleeping`, `race` or `fail` (see `_remove`).
        self.removal: dict[str, str] = {}
        # Backups, restore, the hub's and the NCP's firmware updates.
        self.maint = FakeMaintenance(self)
        # The alarm panel (`alarm/*`, API 1.16) and its code; `alarm_build`
        # False: a build without it (zrh-gw03 answers `unsupported`).
        self.alarm = FakeAlarm()
        self.alarm_build = True
        # This many `alarm/get` go unanswered (a hub that times out).
        self.alarm_silent = 0
        self.sockets: list[tuple[web.WebSocketResponse, dict[int, set[str]]]] = []
        self.connections = 0
        self.seq = 0
        # `network/events` (API 1.4), oldest first.
        self.network_log: list[dict[str, Any]] = []
        # The Green Power pairing window.
        self.gp_open = False
        self.port = 0
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

    async def start(self, port: int = 0) -> None:
        """Listen on 127.0.0.1."""
        app = web.Application()
        app.router.add_get("/api", self._handler)
        app.router.add_get("/index.json", self._index)
        app.router.add_get("/files/{name}", self._file)
        # The safeboot layout's updater, on the hub's address while it runs.
        app.router.add_get("/status", self.maint.updater_status)
        app.router.add_post("/upload", self.maint.updater_upload)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, "127.0.0.1", port or self.port)
        await self._site.start()
        server = self._site._server
        assert server is not None
        self.port = server.sockets[0].getsockname()[1]

    async def _index(self, _request: web.Request) -> web.Response:
        return web.json_response(self.ota_index or [])

    async def _file(self, request: web.Request) -> web.Response:
        return web.Response(body=self.files[request.match_info["name"]])

    async def stop(self) -> None:
        """Close all connections and stop listening; fails when the
        integration sent a request the hub's API schema refuses."""
        await self.drop()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        assert self.schema_problems == [], self.schema_problems

    async def drop(self) -> None:
        """Close all connections (the hub rebooted or Wi-Fi dropped)."""
        for ws, _ in list(self.sockets):
            await ws.close()
        self.sockets.clear()

    def calls(self, req_type: str) -> list[dict[str, Any]]:
        """Received requests of one type."""
        return [r for r in self.requests if r.get("type") == req_type]

    async def _remove(self, req: dict[str, Any], ok: Any, err: Any) -> None:
        """`devices/remove`: before API 1.6 the device goes at once; since,
        as the hub's: `removal` picks what each device does (`confirm`, the
        default; `sleeping`: its request waits, `end_removal` ends it;
        `race`: asleep, but it confirms right after the `removing` answer,
        read together with it; `fail`: no answer within 15 s)."""
        dev = req.get("device")
        if dev not in self.devices:
            await err("not_found", f"no device {dev}")
            return
        if not api_has(self.api_version, API_REMOVAL_WAIT):
            await self._forget(dev, answer=ok(None))
            return
        if req.get("cancel"):
            if "removal" not in self.devices[dev]:
                await err("invalid_value", f"{dev} is not being removed")
                return
            await self.end_removal(dev, "cancelled")
            await ok({"status": "cancelled"})
            return
        if req.get("force"):
            if "removal" in self.devices[dev]:
                await self._outcome(dev, "removed")
            await self._forget(dev, answer=ok({"status": "removed"}))
            return
        mode = self.removal.get(dev, "confirm")
        wait = 3600.0 if mode in ("sleeping", "race") else 15.0
        await self._set_removal(
            dev, removal="removing", removal_since=NOW, removal_deadline=NOW + wait
        )
        if mode in ("sleeping", "race"):
            await ok({"status": "removing", "deadline": NOW + wait})
            if mode == "race":
                await self.end_removal(dev, "removed")
        elif mode == "fail":
            await self.end_removal(dev, "remove_failed", answer=lambda m: err("remove_failed", m))
        else:
            await self._outcome(dev, "removed")
            await self._forget(dev, answer=ok({"status": "removed"}))

    async def end_removal(
        self,
        dev: str,
        status: str,
        message: str = "no answer from the device",
        answer: Any = None,
    ) -> None:
        """A removal ends as the hub ends it: `device_removal`, then the record."""
        if status == "removed":
            await self._outcome(dev, status)
            await self._forget(dev)
            return
        if status == "remove_failed":
            await self._outcome(dev, status, reason="no_response", message=message)
            if answer is not None:
                await answer(message)
            await self._set_removal(
                dev,
                removal="remove_failed",
                removal_since=NOW + 15,
                removal_reason="no_response",
                removal_message=message,
            )
            return
        await self._outcome(dev, status)
        await self._set_removal(dev)

    async def _set_removal(self, dev: str, **fields: Any) -> None:
        rec = {k: v for k, v in self.devices[dev].items() if not k.startswith("removal")}
        self.devices[dev] = rec | fields
        await self.push("devices", {"topic": "device_updated", "device": self.devices[dev]})

    async def _outcome(self, dev: str, status: str, **extra: Any) -> None:
        await self.push(
            "devices", {"topic": "device_removal", "device": dev, "status": status, **extra}
        )

    async def _forget(self, dev: str, answer: Any = None) -> None:
        """The device goes; `answer` (a coroutine) is sent before `device_removed`."""
        self.devices.pop(dev)
        for uid in [u for u, e in self.entities.items() if e["device"] == dev]:
            self.entities.pop(uid)
            self.states.pop(uid, None)
        if answer is not None:
            await answer
        await self.push("devices", {"topic": "device_removed", "id": dev})

    async def push(self, topic_group: str, event: dict[str, Any]) -> None:
        """Send an event to every subscription of `topic_group`."""
        self.seq += 1
        for ws, subs in list(self.sockets):
            for sub_id, topics in subs.items():
                if topic_group in topics:
                    await ws.send_str(
                        json.dumps({"type": "event", "id": sub_id, "seq": self.seq, "event": event})
                    )

    async def push_alarm(self, **changes: Any) -> None:
        """An `alarm_panel` event (a keypad or a delay changed the panel)."""
        self.alarm.panel.update(changes)
        await self.push("network", {"topic": "alarm_panel", **self.alarm.record()})

    async def push_state(self, uid: str, value: Any, **attributes: Any) -> None:
        """An `entity_state` delta."""
        msg = state(uid, value, **attributes)
        self.states[uid] = msg
        await self.push("entities", {"topic": "entity_state", **msg})

    def fewer_keys(self, req: dict[str, Any]) -> str | None:
        """Why a hub with API 1.19 refuses a restore or an import of more keys than fit."""
        if (
            self.key_room is None
            or not api_has(self.api_version, API_LINK_KEY_ROOM)
            or req.get("confirm_fewer_keys")
        ):
            return None
        fit, keys, update = self.key_room
        if fit is None:
            return (
                "the hub cannot find out how many link keys this radio keeps, and the backup has "
                f"those of {keys} devices. Devices whose key does not fit would keep working, but "
                "may have to be paired again when they lose the network. Nothing was changed; set "
                "confirm_fewer_keys to go on"
            )
        update_first = (
            "Update the radio first (web page: Zigbee radio firmware): from NCP 0.1.14 on it "
            "keeps up to 256, on a CC2652P7 128. "
        )
        return (
            f"this radio keeps the link keys of only {fit} of the backup's {keys} devices. The "
            "others would keep working, but may have to be paired again when they lose the "
            f"network. {update_first if update else ''}Nothing was changed; set "
            "confirm_fewer_keys to go on without them"
        )

    def without_key(self) -> dict[str, Any]:
        """`devices_without_key` of an answer (API 1.19)."""
        if self.key_room is None or not api_has(self.api_version, API_LINK_KEY_ROOM):
            return {}
        left = self.key_room[1] - (self.key_room[0] or 0)
        named = [{"id": "zb:0017880100f1e2d3", "name": "Hall light"}]
        return {"devices_without_key": {"count": left, "devices": named[:left]}}

    async def _import(self, kind: str, req: dict[str, Any], ok: Any, err: Any) -> None:
        """`network/import(/preview)`, staged like the hub: rows per batch."""
        if "document" in req:
            self.import_stage = {"devices": [], "groups": [], "network_devices": 0}
            self.import_stage["network"] = req["document"]["network"]
            self.import_stage["refusal"] = self.fewer_keys(req)
            for k in ("devices", "groups"):
                self.import_stage[k] += req["document"].get(k) or []
        stage = self.import_stage
        stage["devices"] += req.get("devices") or []
        stage["groups"] += req.get("groups") or []
        stage["network_devices"] += len(req.get("network_devices") or [])
        rows = [
            {
                "ieee": d["ieee"],
                "id": f"zb:{d['ieee']}",
                "name": d.get("name"),
                "model": d.get("model"),
                "status": "skip" if d.get("type") in ("coordinator", "green_power") else "new",
            }
            for d in req.get("devices") or []
        ]
        if req.get("more"):
            await ok({"staged_devices": len(stage["devices"]), "devices": rows})
            return
        net = stage["network"]
        imported = [
            d for d in stage["devices"] if d.get("type") not in ("coordinator", "green_power")
        ]
        summary = {
            "new": len(imported),
            "replace": 0,
            "keep": 0,
            "skip": len(stage["devices"]) - len(imported),
        }
        network = {
            "ext_pan_id": net["extended_pan_id"],
            "action": "restore",
            "needs": ["force"],
            "devices": stage["network_devices"],
        }
        if kind == "network/import/preview":
            await ok(
                {
                    "network": network,
                    "devices": rows,
                    "summary": summary,
                    "restore_check": {"code": "invalid_value", "message": stage["refusal"]}
                    if stage["refusal"]
                    else "ok",
                    "groups": len(stage["groups"]),
                    "not_imported": {"count": 0, "devices": []},
                }
            )
            return
        if stage["refusal"]:
            await err("invalid_value", stage["refusal"])
            return
        await ok(
            {
                "network": {**network, "action": "restored", **self.without_key()},
                "devices": summary,
                "groups": len(stage["groups"]),
                "failed": 0,
                "removed": 0,
                "stored": self.import_stored,
                "backup": {"secret": "keys"},
            }
        )
        for d in imported:
            rec = device(
                f"zb:{d['ieee']}",
                d.get("manufacturer") or "?",
                d.get("model") or "?",
                name=d.get("name") or d.get("model"),
                interview="imported",
            )
            self.devices[rec["id"]] = rec
            await self.push("devices", {"topic": "device_added", "device": rec})

    def snapshot(self) -> dict[str, Any]:
        """The subscription snapshot."""
        return {
            "topic": "snapshot",
            "devices": copy.deepcopy(list(self.devices.values())),
            "entities": copy.deepcopy(list(self.entities.values())),
            "states": copy.deepcopy(list(self.states.values())),
        }

    async def _handler(self, request: web.Request) -> web.WebSocketResponse:
        if self.maint.updater is not None:
            # The hub is away: its updater runs (no API).
            raise web.HTTPServiceUnavailable
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.connections += 1
        hello = {"type": "auth_required", "hub": self.name, "api_version": self.api_version}
        if self.link is not None:
            hello["link"] = self.link
        await ws.send_json(hello)
        msg = await ws.receive()
        if msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.CLOSING):
            # A link client that found no button.
            return ws
        auth = json.loads(msg.data) if msg.type == WSMsgType.TEXT else {}
        while auth.get("type") == "hub/link/start":
            self.requests.append(auth)
            self.schema_problems += [f"hub/link/start: {e}" for e in SCHEMA.client_errors(auth)]
            await self._link(ws, auth.get("id"))
            msg = await ws.receive()
            if msg.type != WSMsgType.TEXT:
                # The client took the token and left.
                return ws
            auth = json.loads(msg.data)
        if msg.type == WSMsgType.TEXT:
            self.schema_problems += [f"auth: {e}" for e in SCHEMA.client_errors(auth)]
        if auth.get("token") != self.token:
            await ws.send_json({"type": "auth_invalid", "message": "unauthorized"})
            await ws.close()
            return ws
        await ws.send_json(
            {
                "type": "auth_ok",
                "hub": self.name,
                "api_version": self.api_version,
                "zdef_versions": [1],
                "features": ["expr-v1", "gp"],
            }
        )
        subs: dict[int, set[str]] = {}
        entry = (ws, subs)
        self.sockets.append(entry)
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                req = json.loads(msg.data)
                self.requests.append(req)
                self.schema_problems += [
                    f"{req.get('type')}: {e}" for e in SCHEMA.client_errors(req)
                ]
                await self._answer(ws, subs, req)
        finally:
            if entry in self.sockets:
                self.sockets.remove(entry)
        return ws

    async def _link(self, ws: web.WebSocketResponse, rid: Any) -> None:
        """`hub/link/start` before `auth`, as `link` and `link_answer` say."""
        # As the hub: `link_waiting` only for the request that waits (not
        # one refused at once: `forbidden`, `busy`, `conflict`).
        if self.link is None:
            code = "unsupported"
        elif self.link_answer in ("granted", "silent", "timeout"):
            await ws.send_json({"type": "link_waiting", "id": rid, "left_s": 59})
            if self.link_answer == "silent":
                return
            if self.link_answer == "granted":
                await ws.send_json(
                    {"type": "result", "id": rid, "success": True, "result": {"token": self.token}}
                )
                return
            code = self.link_answer
        else:
            code = self.link_answer
        await ws.send_json(
            {
                "type": "result",
                "id": rid,
                "success": False,
                "error": {"code": code, "message": code},
            }
        )

    async def _answer(
        self, ws: web.WebSocketResponse, subs: dict[int, set[str]], req: dict[str, Any]
    ) -> None:
        rid = req.get("id")
        kind = req.get("type")

        async def ok(result: Any = None) -> None:
            if kind in SCHEMA.defs["results"]:
                self.schema_problems += [
                    f"the fake's {kind} result: {e}" for e in SCHEMA.errors(result, "results", kind)
                ]
            await ws.send_json({"type": "result", "id": rid, "success": True, "result": result})

        async def err(code: str, message: str) -> None:
            await ws.send_json(
                {
                    "type": "result",
                    "id": rid,
                    "success": False,
                    "error": {"code": code, "message": message},
                }
            )

        if await self.maint.answer(ws, req, ok, err):
            return
        if kind == "hub/info" and self.hang_after_connect and subs:
            return
        if kind == "hub/info" and self.hub_info:
            extra = (
                {"ota": {"store": self.ota_store, "stream": True, "chunk_max": 4096}}
                if self.ota is not None
                else {}
            )
            await ok(
                extra
                | self.maint.info()
                | ({"version": self.version} if self.version else {})
                | {
                    "name": self.name,
                    "api_version": self.api_version,
                    "advanced": False,
                    "features": ["expr-v1", "gp"],
                    "seq": self.seq,
                    "devices": len(self.devices),
                    "entities": len(self.entities),
                    **(
                        {"coordinator_ieee": self.coordinator_ieee}
                        if self.coordinator_ieee is not None
                        else {}
                    ),
                    **self.ncp_info,
                    **(
                        {"automations": {"format": 1, "max_rules": 64}}
                        if self.automations is not None
                        else {}
                    ),
                }
            )
        elif kind == "subscribe":
            topics = set(req.get("topics", []))
            known = {"devices", "entities", "events", "gp"}
            if self.catalog is not None:
                known.add("catalog")
            if api_has(self.api_version, API_NETWORK):
                known.add("network")
            if self.automations is not None:
                known.add("automations")
            if self.ota is not None:
                known.add("ota")
            if topics - known:
                await err("invalid_value", f"unknown topics {sorted(topics - known)}")
                return
            subs[rid] = topics
            await ok({"seq": self.seq})
            snap = self.snapshot() if topics != {"catalog"} else {"topic": "snapshot"}
            if "network" in topics:
                snap["network"] = copy.deepcopy(self.network)
            if "gp" in topics:
                snap["gp_commissioning"] = {"open": self.gp_open}
            await ws.send_json({"type": "event", "id": rid, "seq": self.seq, "event": snap})
        elif kind == "entities/command":
            if error := self.command_errors.get(req["uid"]):
                await err(error["code"], error["message"])
            else:
                await ok({"status": "ok"})
        elif kind == "network/permit_join":
            if not req.get("target"):
                # The hub caps the window; no `permit_join` event (as the
                # real NCP today).
                self.network["permit_join_s"] = min(req["duration_s"], self.permit_join_cap)
            await ok(None)
        elif kind in ("network/import/preview", "network/import"):
            await self._import(kind, req, ok, err)
        elif kind == "network/info" and api_has(self.api_version, API_NETWORK):
            await ok(copy.deepcopy(self.network))
        elif kind == "network/events" and api_has(self.api_version, API_NETWORK_LOG):
            await ok(copy.deepcopy(self.network_log))
        elif kind == "devices/remove":
            await self._remove(req, ok, err)
        elif kind == "devices/diagnostics":
            await ok({"frames": [], "gp_data": {"key": "00112233445566778899aabbccddeeff"}})
        elif kind in ("devices/reinterview", "devices/reconfigure"):
            await ok({"started": True})
        elif kind in ("hub/time", "hub/time/set") and self.time is not None:
            if kind == "hub/time/set" and "tz" in req:
                self.time["tz"] = req["tz"]
                self.time["tz_name"] = req.get("tz_name") or None
            await ok(
                {"time_synced": True}
                | {k: v for k, v in self.time.items() if self.time_names or k != "tz_name"}
                | {"servers": ["pool.ntp.org"]}
            )
        elif kind.startswith("alarm/") and api_has(self.api_version, API_ALARM):
            if not self.alarm_build:
                await err("unsupported", "the alarm panel is not in this firmware build (zrh-gw03)")
                return
            if kind == "alarm/get" and self.alarm_silent > 0:
                self.alarm_silent -= 1
                return
            code, result = self.alarm.answer(req)
            if code is not None:
                await err(code, result)
                return
            await ok(result)
            if kind != "alarm/get":
                await self.push_alarm()
        elif kind.startswith("automations/") and self.automations is not None:
            await self._answer_automations(req, ok, err)
        elif kind.startswith(("catalog/", "definitions/")) and self.catalog is not None:
            await self._answer_catalog(ws, req, ok, err)
        elif kind == "ota/devices/list" and self.ota is not None:
            await ok(copy.deepcopy(list(self.ota.values())))
        elif kind == "ota/start" and self.ota is not None:
            await ok({"sleepy": False})
            if req.get("image", 0) >= 0x1_0000:
                await ws.send_json(
                    {"type": "ota/block_needed", "session": req["image"], "offset": 0, "len": 4096}
                )
        elif kind == "ota/stream/offer" and self.ota is not None:
            head = base64.b64decode(req["header"])
            await ok(
                {
                    "session": 0x1_0000,
                    "manufacturer_code": int.from_bytes(head[10:12], "little"),
                    "image_type": int.from_bytes(head[12:14], "little"),
                    "file_version": int.from_bytes(head[14:18], "little"),
                    "devices": [],
                }
            )
        elif kind == "ota/block_data" and self.ota is not None:
            self.streamed[(req["session"], req["offset"])] = base64.b64decode(req["data"])
            await ok(None)
        elif kind == "ota/stream/close" and self.ota is not None:
            await ok(None)
        elif kind == "ota/status" and self.ota is not None:
            url = f"http://127.0.0.1:{self.port}/index.json" if self.ota_index is not None else ""
            await ok({"settings": {"policy": "manual", "index_url": url}, "chunk_max": 4096})
        elif kind == "ota/upload/begin" and self.ota is not None:
            upload = len(self.uploads) + 1
            self.uploads[upload] = bytearray()
            await ok({"upload": upload, "offset": 0, "chunk_max": 4096})
        elif kind == "ota/upload/chunk" and self.ota is not None:
            buf = self.uploads[req["upload"]]
            assert req["offset"] == len(buf)
            buf.extend(base64.b64decode(req["data"]))
            await ok({"written": len(buf)})
        elif kind == "ota/upload/commit" and self.ota is not None:
            image = {"image": 40 + req["upload"], "size": len(self.uploads[req["upload"]])}
            self.images.append(image)
            await ok(image)
        elif kind == "network/install_code/add" and "install_codes" in (
            self.maint.maintenance or []
        ):
            # The hub reads and checks the code (docs/install-codes.md);
            # here a code ending in C3B4 has a bad CRC.
            code = req["code"]
            if code.upper().endswith("C3B4"):
                await err("invalid_value", "code: the CRC does not match: a mistyped digit?")
            elif "Z:" not in code and "ieee" not in req:
                await err(
                    "invalid_value", "ieee: the device's IEEE address (the code's text has none)"
                )
            else:
                await ok(
                    {
                        "device": "zb:0017880108a1b2c3",
                        "expires_in_s": req.get("ttl_s", 3600),
                        "format": "csa_qr" if "Z:" in code else "hex",
                        "code_bytes": 16,
                    }
                )
        else:
            await err("invalid_format", f"unknown variant `{kind}`")

    async def _answer_automations(self, req: dict[str, Any], ok, err) -> None:
        rules = self.automations
        assert rules is not None
        kind = req["type"]
        if kind == "automations/list":
            await ok({"time_synced": True, "rules": copy.deepcopy(list(rules.values()))})
            return
        rule = rules.get(req.get("automation", ""))
        if rule is None:
            await err("not_found", f"no automation {req.get('automation')}")
        elif kind in ("automations/enable", "automations/disable"):
            rule["enabled"] = kind == "automations/enable"
            await ok(copy.deepcopy(rule))
            await self.push("automations", {"topic": "automation_updated", "automation": rule})
        elif kind == "automations/run":
            rule["runs"] = rule.get("runs", 0) + 1
            await ok({"run": rule["runs"], "trace": {"result": "done"}})
            await self.push(
                "automations",
                {
                    "topic": "automation_run",
                    "automation": rule["id"],
                    "run": rule["runs"],
                    "result": "done",
                    "time": 4100.0,
                },
            )
        else:
            await err("invalid_format", f"unknown variant `{kind}`")

    async def _answer_catalog(
        self, ws: web.WebSocketResponse, req: dict[str, Any], ok, err
    ) -> None:
        cat = self.catalog
        assert cat is not None
        kind = req["type"]
        if kind == "catalog/status":
            await ok(cat.status())
        elif kind == "catalog/config":
            cat.config.update(
                {k: req[k] for k in ("base_url", "auto_update", "auto_fetch") if k in req}
            )
            await ok(dict(cat.config))
        elif kind == "catalog/upload_chunk":
            code, result = cat.chunk(req)
            if code is not None:
                await err(code, result)
                return
            if cat.drop_after_chunks is not None:
                cat.drop_after_chunks -= 1
                if cat.drop_after_chunks <= 0:
                    # Stored, but the answer never arrives.
                    cat.drop_after_chunks = None
                    await ws.close()
                    return
            await ok(result)
        elif kind == "catalog/commit":
            code, result, event = cat.commit(req)
            if code is not None:
                await err(code, result)
                return
            await ok(result)
            if event is not None:
                await self.push("catalog", event)
        elif kind == "catalog/abort":
            cat.upload = None
            await ok(None)
        elif kind == "catalog/update" and cat.mode is not None:
            if not cat.mode.get("self_fetch"):
                await err("unsupported", "this hub does not download the catalog itself")
                return
            cat.updates += 1
            await ok({"started": True, "sync": dict(cat.sync or {})})
        elif kind == "definitions/fetch":
            shards = next(
                (m["shards"] for m in cat.missing if m["device"] == req.get("device")), []
            )
            await ok({"device": req.get("device"), "shards": shards})
        else:
            await err("invalid_format", f"unknown variant `{kind}`")


class ReleaseServer:
    """The catalog mirror: release files over HTTP on 127.0.0.1."""

    def __init__(self, files: dict[str, bytes]) -> None:
        """Serves `files` under `/latest/`."""
        self.files = files
        self.requests: list[str] = []
        self.port = 0
        self._runner: web.AppRunner | None = None

    @property
    def base_url(self) -> str:
        """The mirror's base URL."""
        return f"http://127.0.0.1:{self.port}/latest"

    async def start(self) -> None:
        """Listen."""
        app = web.Application()
        app.router.add_get("/latest/{name}", self._handler)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        server = site._server
        assert server is not None
        self.port = server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        """Stop listening."""
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _handler(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        self.requests.append(name)
        if name not in self.files:
            raise web.HTTPNotFound
        return web.Response(body=self.files[name], content_type="application/octet-stream")
