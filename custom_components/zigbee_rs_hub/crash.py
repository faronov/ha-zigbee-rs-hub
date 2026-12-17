"""The hub's crash reports (hub API 1.7: `hub/crash*`, `crash` in `hub/system`).

The hub keeps its last three crash records: the firmware that crashed
(version, commit, ELF SHA-256), when (boot ID, uptime, time), why (reset
kind, the exception, abort or assert text, the Rust panic message), where
(task, registers, backtrace), the failed allocations, the log before the
crash and, on the Thread BR board's S3, the core dump in flash. Each
record nobody has seen yet is a repair issue "zigbee-rs hub crashed"
(`crash_report_<entry>_<record>`) with its Markdown report (`report_text`,
as the hub's web UI writes it; the list has no log lines, which come with
one record: `hub/crash {record}`). Its fix flow saves the report with the
log and the core dump to `/config/zigbee_rs_hub/crash/` (administrators:
also a download link, `CoredumpView`), opens a prefilled
GitHub issue on request (Home Assistant uploads nothing) and marks the
record seen on the hub (`hub/crash/ack`), which ends the issue. A record
seen or cleared elsewhere (the hub's web UI) ends its issue too
(`crash_updated`, the next connection). Hubs before API 1.7 keep the
reset-reason issue of monitor.py.
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from http import HTTPStatus
import logging
import os
import re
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
# The hub release whose `zigbee-rs-hub-<version>-elf.tar.zst` has the ELFs.
RELEASE_URL = "https://github.com/faronov/zigbee-rs-hub/releases/tag/hub-v{version}"
# GitHub refuses longer new-issue URLs (about 8 KB).
URL_MAX = 7500
# Bytes per `hub/crash/coredump` request (the hub's maximum).
CHUNK = 8192
# Largest core dump read (the S3's partition is 64 KiB).
COREDUMP_MAX = 1024 * 1024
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


def _duration(s: int) -> str:
    if s < 3600:
        return f"{s // 60} min {s % 60} s"
    return f"{s // 3600} h {s // 60 % 60} min"


def _hex(v: Any) -> int:
    """A register's value (`0x…` text), 0 when absent or not a number."""
    try:
        return int(str(v), 16)
    except ValueError:
        return 0


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _decoding(
    record: dict[str, Any],
    version: str,
    sha: str,
    backtrace: list[str],
    addresses: list[str],
    caller: str | None,
    dump: Any,
) -> list[str]:
    """The backtrace and how to decode it (addr2line, the core dump)."""
    fw = record.get("firmware") or {}
    lines: list[str] = []
    corrupted = " (corrupted after the last frame)" if record.get("backtrace_corrupted") else ""
    lines += ["", f"Backtrace{corrupted}:", "```", " ".join(backtrace), "```"]
    if caller:
        lines += [
            "",
            f"The abort's caller (a failed `assert()` in images with silent assertions): `{caller}`",
        ]
    release = re.search(r"-(\d.*)", version)
    if fw.get("release") and release:
        v = release.group(1)
        elf = (
            f"the ELF whose SHA-256 is `{sha}` (`ELF-SHA256SUMS`) in"
            f" `zigbee-rs-hub-{v}-elf.tar.zst` of {RELEASE_URL.format(version=v)}"
        )
    else:
        elf = f"the ELF of this build (SHA-256 `{sha}`)"
    chip = "esp32" if version.startswith("zrh-") else "esp32s3"
    lines += [
        "",
        f"Decode with {elf}:",
        "```",
        f"xtensa-{chip}-elf-addr2line -pfiaC -e app.elf {' '.join(addresses)}",
    ]
    if dump:
        lines.append("espcoredump.py info_corefile -c dump.elf app.elf")
    lines.append("```")
    return lines


def report_text(record: dict[str, Any]) -> str:
    """The Markdown report of a crash record, as the hub's web UI writes it (Copy report).

    Firmware, when, why, where, the backtrace (the abort's caller first: a
    failed `assert()` in images with silent assertions) and how to decode it:
    with the release's ELF archive for a release build, else this build's
    ELF; the core dump command when the crash wrote one; the log lines if
    the record has them (`hub/crash {record}`).
    """
    fw = record.get("firmware") or {}
    version = str(fw.get("version") or "unknown")
    sha = str(fw.get("elf_sha256") or "")
    regs = record.get("registers") or {}
    backtrace = [str(p) for p in record.get("backtrace") or []]
    reason = str(record.get("reason") or "")
    abort = re.search(r"abort\(\) was called at PC (0x[0-9a-fA-F]+)", reason)
    caller = abort.group(1) if abort else None
    addresses = list(dict.fromkeys(a for a in [caller, *backtrace] if a))
    # Registers and a backtrace to decode (not the Linux hub's Rust panics).
    native = bool(backtrace) or _hex(regs.get("pc")) != 0
    when = (
        datetime.fromtimestamp(record["time"], UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
        if _num(record.get("time"))
        else "clock not set"
    )
    if _num(record.get("uptime_s")):
        when += f", {_duration(int(record['uptime_s']))} after boot"
    if record.get("boot_id"):
        when += f" (boot `{record['boot_id']}`)"
    kind = record.get("kind")
    lines = [
        f"### zigbee-rs hub crash report #{record.get('id')}",
        "",
        f"- **Firmware:** `{version}`, commit `{fw.get('commit') or 'unknown'}`, ELF SHA-256 `{sha}`",
        f"- **Crashed:** {when}",
        f"- **Reset:** {str(record.get('reset') or '-').replace('_', ' ')}{', ' + kind if kind else ''}",
    ]
    if reason:
        lines.append(f"- **Reason:** `{reason}`")
    if record.get("panic"):
        lines.append(f"- **Rust panic:** `{str(record['panic']).replace(chr(10), ' ')}`")
    core = record.get("core")
    lines.append(
        f"- **Task:** `{record.get('task') or '-'}`{f' on core {core}' if core is not None else ''}"
    )
    if native:
        lines.append(
            f"- **Registers:** PC {regs.get('pc')} A0 {regs.get('a0')} SP {regs.get('sp')}"
            f" EXCCAUSE {regs.get('exccause')} EXCVADDR {regs.get('excvaddr')}"
        )
    alloc = record.get("alloc_failures")
    if isinstance(alloc, dict) and alloc.get("count"):
        lines.append(
            f"- **Failed allocations:** {alloc['count']}, the last {alloc.get('last_size')} B"
            f" (caps 0x{int(alloc.get('last_caps') or 0):x}) {int(alloc.get('last_ms') or 0) / 1000:g} s after boot"
        )
    dump = record.get("coredump")
    if dump:
        where = "in the hub's flash" if record.get("coredump_available") else "no longer in flash"
        lines.append(f"- **Core dump:** {dump.get('size')} B ({where})")
    if native:
        lines += _decoding(record, version, sha, backtrace, addresses, caller, dump)
    log = record.get("log")
    if log:
        text = "\n".join(str(line) for line in log).replace("```", "'''")
        lines += [
            "",
            "<details><summary>Log before the crash</summary>",
            "",
            "```",
            text,
            "```",
            "</details>",
        ]
    return "\n".join(lines) + "\n"


def github_url(record: dict[str, Any]) -> str:
    """A prefilled new issue in the hub's repository with the report (cut to fit a URL)."""
    fw = record.get("firmware") or {}
    title = f"Hub crash: {fw.get('version') or 'unknown firmware'}, {str(record.get('reset', '')).replace('_', ' ')}: {_reason(record)}"
    body = report_text(record)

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
                    "hub": self.hub.display_name,
                    "record": str(record["id"]),
                    "version": str(fw.get("version") or "-"),
                    "time": _when(record),
                    "reset": str(record.get("reset", "-")).replace("_", " "),
                    "reason": reason,
                    "task": str(record.get("task") or "-"),
                    "report": report_text(record),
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

    async def async_record(self, record: int) -> dict[str, Any]:
        """One record with its log lines (`hub/crash {record}`)."""
        answer = await self.hub.async_request("hub/crash", record=record)
        found = [r for r in (answer or {}).get("records") or [] if isinstance(r, dict)]
        if not found:
            raise HomeAssistantError(f"the hub keeps no crash record {record}")
        return found[0]

    async def async_coredump(self, record: int) -> bytes:
        """The record's core dump (the ELF core file), read whole."""
        dump = bytearray()
        while True:
            piece = await self.hub.async_request(
                "hub/crash/coredump", offset=len(dump), length=CHUNK
            )
            if piece.get("record") != record:
                raise HomeAssistantError(
                    f"the core dump in the hub's flash is not crash {record}'s"
                )
            data = base64.b64decode(piece.get("data") or "")
            dump += data
            if len(dump) > COREDUMP_MAX:
                raise HomeAssistantError("the hub's core dump is larger than any it keeps")
            if piece.get("done") or not data:
                return bytes(dump)

    def file_base(self, record: int) -> str:
        """`<hub>-crash-<record>`."""
        return f"{slugify(self.hub.entry.title) or 'zigbee_rs_hub'}-crash-{record}"

    async def async_save(self, record: int) -> dict[str, str | None]:
        """The report (with the log) and the core dump into /config/zigbee_rs_hub/crash/; their paths.

        `<hub>-crash-<record>.md`, and `-coredump.elf` if the hub has the dump.
        """
        rec = await self.async_record(record)
        report = report_text(rec)
        directory = self.hass.config.path(*CRASH_DIR)
        base = os.path.join(directory, self.file_base(record))
        dump = await self.async_coredump(record) if rec.get("coredump_available") else b""

        def write() -> None:
            os.makedirs(directory, exist_ok=True)
            with open(f"{base}.md", "w", encoding="utf-8") as f:
                f.write(report)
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

    async def get(self, request: web.Request, entry_id: str, record: str) -> web.Response:
        """`hub/crash/coredump` as `<hub>-crash-<record>-coredump.elf` (with its length)."""
        if not request[KEY_HASS_USER].is_admin:
            raise Unauthorized
        hass = request.app[KEY_HASS]
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED:
            return self.json_message("No such hub", HTTPStatus.NOT_FOUND)
        hub = entry.runtime_data
        if not record.isdigit():
            return self.json_message("No such crash record", HTTPStatus.NOT_FOUND)
        # Read whole first (at most the 64 KiB partition): a download cut
        # short by the hub would otherwise end as a truncated ELF file.
        try:
            dump = await hub.crashes.async_coredump(int(record))
        except HomeAssistantError as err:
            return self.json_message(str(err), HTTPStatus.NOT_FOUND)
        name = f"{hub.crashes.file_base(int(record))}-coredump.elf"
        return web.Response(
            body=dump,
            content_type="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{name}"'},
        )
