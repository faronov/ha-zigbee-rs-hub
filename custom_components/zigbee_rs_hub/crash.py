"""The hub's crash reports (hub API 1.7: `hub/crash*`, `crash` in `hub/system`).

The hub keeps its last three crash records: the firmware that crashed
(version, commit, ELF SHA-256), when (boot ID, uptime, time), why (reset
kind, the exception, abort or assert text, the Rust panic message), where
(task, registers, backtrace), the failed allocations, the log before the
crash and, on the Thread BR board's S3, the core dump in flash. Each
record nobody has seen yet is a repair issue "zigbee-rs hub crashed"
(`crash_report_<entry>_<record>`) with the hub's Markdown report. Its fix
flow saves the report and the core dump to `/config/zigbee_rs_hub/crash/`
(administrators: also a download link, `CoredumpView`), opens a prefilled
GitHub issue on request (Home Assistant uploads nothing) and marks the
record seen on the hub (`hub/crash/ack`), which ends the issue. A record
seen or cleared elsewhere (the hub's web UI) ends its issue too
(`crash_updated`, the next connection). Hubs before API 1.7 keep the
reset-reason issue of monitor.py.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from datetime import datetime
from http import HTTPStatus
import logging
import os
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from aiohttp import web

from homeassistant.components.http import KEY_HASS, KEY_HASS_USER, HomeAssistantView
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.util import dt as dt_util, slugify

from .const import DOMAIN, EVENT_HUB

if TYPE_CHECKING:
    from .hub import ZigbeeRsHub

_LOGGER = logging.getLogger(__name__)

ISSUE_CRASH_REPORT = "crash_report"
# Where the fix flow and the service `save_crash_report` put the files.
CRASH_DIR = ("zigbee_rs_hub", "crash")
GITHUB_NEW_ISSUE = "https://github.com/faronov/zigbee-rs-hub/issues/new"
# GitHub refuses longer new-issue URLs (about 8 KB).
URL_MAX = 7500
# Bytes per `hub/crash/coredump` request (the hub's maximum).
CHUNK = 8192
COREDUMP_URL = "/api/zigbee_rs_hub/{entry_id}/crash/{record}/coredump"


def supported(system: dict[str, Any] | None) -> bool:
    """A hub that keeps crash records: its `hub/system` `crash` counts them."""
    crash = (system or {}).get("crash")
    return isinstance(crash, dict) and isinstance(crash.get("records"), int)


def issue_ident(entry_id: str, record: int) -> str:
    """The repair issue of one crash record."""
    return f"{ISSUE_CRASH_REPORT}_{entry_id}_{record}"


def _when(record: dict[str, Any]) -> str:
    t = record.get("time")
    if isinstance(t, (int, float)) and not isinstance(t, bool):
        return dt_util.as_local(datetime.fromtimestamp(t, dt_util.UTC)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    return "-"


def _reason(record: dict[str, Any]) -> str:
    return str(record.get("panic") or record.get("reason") or record.get("kind") or "-")


def github_url(record: dict[str, Any]) -> str:
    """A prefilled new issue in the hub's repository with the report (cut to fit a URL)."""
    fw = record.get("firmware") or {}
    title = f"Hub crash: {fw.get('version') or 'unknown firmware'}, {str(record.get('reset', '')).replace('_', ' ')}: {_reason(record)}"
    body = str(record.get("report") or "")

    def url(text: str) -> str:
        return f"{GITHUB_NEW_ISSUE}?{urlencode({'title': title[:200], 'body': text})}"

    if len(url(body)) > URL_MAX and "<details>" in body:
        # The log before the crash goes first: the saved report keeps it.
        body = (
            body[: body.index("<details>")] + "(The log before the crash is in the saved report.)\n"
        )
    if len(url(body)) > URL_MAX:
        cut = "\n\n(Cut: the whole report is in the saved file.)"
        while len(url(body + cut)) > URL_MAX:
            body = body[: int(len(body) * 0.9)]
        body += cut
    return url(body)


class CrashReports:
    """The hub's kept crash records and their repair issues."""

    def __init__(self, hass: HomeAssistant, hub: ZigbeeRsHub) -> None:
        """Nothing known until the first `refresh`."""
        self.hass = hass
        self.hub = hub
        self.supported = False
        self.records: dict[int, dict[str, Any]] = {}
        self.coredump: dict[str, Any] | None = None

    @property
    def _entry_id(self) -> str:
        return self.hub.entry.entry_id

    async def async_refresh(self) -> None:
        """Read `hub/crash` and bring the repair issues in line with it."""
        try:
            answer = await self.hub.async_request("hub/crash")
        except HomeAssistantError as err:
            _LOGGER.debug("hub/crash failed: %s", err)
            return
        if not isinstance(answer, dict):
            return
        self.supported = True
        self.records = {
            r["id"]: r
            for r in answer.get("records") or []
            if isinstance(r, dict)
            and isinstance(r.get("id"), int)
            and not isinstance(r.get("id"), bool)
        }
        dump = answer.get("coredump")
        self.coredump = dump if isinstance(dump, dict) else None
        self._sync_issues()

    @callback
    def _sync_issues(self) -> None:
        reg = ir.async_get(self.hass)
        prefix = f"{ISSUE_CRASH_REPORT}_{self._entry_id}_"
        wanted = {
            issue_ident(self._entry_id, i): r for i, r in self.records.items() if not r.get("acked")
        }
        for domain, ident in list(reg.issues):
            if domain == DOMAIN and ident.startswith(prefix) and ident not in wanted:
                ir.async_delete_issue(self.hass, DOMAIN, ident)
        for ident, record in sorted(wanted.items(), key=lambda kv: kv[1]["id"]):
            if reg.async_get_issue(DOMAIN, ident) is not None:
                continue  # shown (or dismissed) already
            fw = record.get("firmware") or {}
            reason = _reason(record)
            self.hass.bus.async_fire(
                EVENT_HUB,
                {
                    "device_id": self._hub_device_id(),
                    "device": None,
                    "name": self.hub.entry.title,
                    "type": "hub_crashed",
                    "config_entry_id": self._entry_id,
                    "reason": f"{str(record.get('reset', '')).replace('_', ' ')}: {reason}",
                    "version": fw.get("version"),
                    "record": record["id"],
                },
            )
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                ident,
                data={"entry_id": self._entry_id, "record": record["id"]},
                is_fixable=True,
                is_persistent=True,
                severity=ir.IssueSeverity.ERROR,
                translation_key=ISSUE_CRASH_REPORT,
                translation_placeholders={
                    "hub": self.hub.entry.title,
                    "record": str(record["id"]),
                    "version": str(fw.get("version") or "-"),
                    "time": _when(record),
                    "reset": str(record.get("reset", "-")).replace("_", " "),
                    "reason": reason,
                    "task": str(record.get("task") or "-"),
                    "report": str(record.get("report") or ""),
                },
            )

    def _hub_device_id(self) -> str | None:
        dev = dr.async_get(self.hass).async_get_device(identifiers={self.hub.hub_identifier})
        return dev.id if dev else None

    async def async_ack(self, record: int) -> None:
        """The record is seen (`hub/crash/ack`): its issue goes."""
        await self.hub.async_request("hub/crash/ack", record=record)
        await self.async_refresh()

    def coredump_of(self, record: int) -> bool:
        """The core dump in the hub's flash is this record's crash's."""
        rec = self.records.get(record) or {}
        return bool(rec.get("coredump_available"))

    async def async_coredump(self, record: int) -> AsyncIterator[bytes]:
        """The record's core dump (the ELF core file), in pieces."""
        offset = 0
        while True:
            piece = await self.hub.async_request("hub/crash/coredump", offset=offset, length=CHUNK)
            if piece.get("record") != record:
                raise HomeAssistantError(
                    f"the core dump in the hub's flash is not crash {record}'s"
                )
            data = base64.b64decode(piece.get("data") or "")
            if data:
                yield data
            offset += len(data)
            if piece.get("done") or not data:
                return

    def file_base(self, record: int) -> str:
        """`<hub>-crash-<record>`."""
        return f"{slugify(self.hub.entry.title) or 'zigbee_rs_hub'}-crash-{record}"

    async def async_save(self, record: int) -> dict[str, str | None]:
        """The report and the core dump into /config/zigbee_rs_hub/crash/; their paths.

        `<hub>-crash-<record>.md`, and `-coredump.elf` if the hub has the dump.
        """
        rec = self.records.get(record)
        if rec is None:
            await self.async_refresh()
            rec = self.records.get(record)
        if rec is None:
            raise HomeAssistantError(f"the hub keeps no crash record {record}")
        directory = self.hass.config.path(*CRASH_DIR)
        base = os.path.join(directory, self.file_base(record))
        dump = bytearray()
        if self.coredump_of(record):
            async for piece in self.async_coredump(record):
                dump += piece

        def write() -> None:
            os.makedirs(directory, exist_ok=True)
            with open(f"{base}.md", "w", encoding="utf-8") as f:
                f.write(str(rec.get("report") or ""))
            if dump:
                with open(f"{base}-coredump.elf", "wb") as f:
                    f.write(dump)

        await self.hass.async_add_executor_job(write)
        return {"report": f"{base}.md", "coredump": f"{base}-coredump.elf" if dump else None}


class CoredumpView(HomeAssistantView):
    """The core dump of a hub's crash record as a download (administrators)."""

    url = COREDUMP_URL
    name = "api:zigbee_rs_hub:crash_coredump"
    requires_auth = True

    async def get(self, request: web.Request, entry_id: str, record: str) -> web.StreamResponse:
        """Stream `hub/crash/coredump` as `<hub>-crash-<record>-coredump.elf`."""
        if not request[KEY_HASS_USER].is_admin:
            raise Unauthorized
        hass = request.app[KEY_HASS]
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED:
            return self.json_message("No such hub", HTTPStatus.NOT_FOUND)
        hub = entry.runtime_data
        if not record.isdigit():
            return self.json_message("No such crash record", HTTPStatus.NOT_FOUND)
        pieces = hub.crashes.async_coredump(int(record))
        try:
            first = await anext(pieces, b"")
        except HomeAssistantError as err:
            return self.json_message(str(err), HTTPStatus.NOT_FOUND)
        name = f"{hub.crashes.file_base(int(record))}-coredump.elf"
        resp = web.StreamResponse(
            headers={
                "Content-Type": "application/octet-stream",
                "Content-Disposition": f'attachment; filename="{name}"',
            }
        )
        await resp.prepare(request)
        await resp.write(first)
        try:
            async for piece in pieces:
                await resp.write(piece)
        except HomeAssistantError as err:
            _LOGGER.warning(
                "Core dump download of %s crash %s cut short: %s", entry.title, record, err
            )
        await resp.write_eof()
        return resp
