"""Crash reports (hub API 1.7): the repair issue per unseen crash record, its
fix flow (save, GitHub, seen), the core dump download and the service."""

from __future__ import annotations

import base64
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events

from custom_components.zigbee_rs_hub import crash
from custom_components.zigbee_rs_hub.const import DOMAIN, EVENT_HUB
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

from .fake_hub import FakeHub
from .test_init import wait_for

DUMP = bytes(range(256)) * 70  # 17 920 B: three pieces of 8 KiB


def record(rid: int, **extra: Any) -> dict[str, Any]:
    """A record as the hub keeps it (`hub/crash` adds no log to the list)."""
    return {
        "id": rid,
        "acked": False,
        "running": False,
        "coredump_available": False,
        "recorded": None,
        "reset": "panic",
        "kind": "abort",
        "reason": "abort() was called at PC 0x421bd48c on core 0",
        "panic": None,
        "firmware": {
            "version": "tbr-hub-0.4.5",
            "commit": "6fdd8a347586",
            "elf_sha256": "ab" * 32,
            "release": True,
        },
        "boot_id": "33977575",
        "uptime_s": 3725,
        "time": 1_764_536_400,
        "core": 0,
        "task": "zrhp-link",
        "registers": {
            "pc": "0x4037c318",
            "a0": "0x8037c2e0",
            "sp": "0x3fcb1960",
            "excvaddr": "0x00000000",
            "exccause": 0,
        },
        "backtrace": ["0x4037c315", "0x421bd48c"],
        "backtrace_corrupted": False,
        "alloc_failures": {"count": 2, "last_size": 4096, "last_caps": 6144, "last_ms": 5000},
        "coredump": None,
        **extra,
    }


LOG = ["11-30 20:50:09 INFO ncp: up", "+3.250 WARN app: retry"]


class CrashHub(FakeHub):
    """The fake hub with `hub/system` and the crash records."""

    def __init__(self) -> None:
        super().__init__()
        self.api_version = "1.7"
        self.records: list[dict[str, Any]] = []
        self.dump: bytes | None = None
        self.dump_record: int | None = None
        # `hub/crash/coredump` fails from this offset on (a hub gone mid-read).
        self.dump_fails_at: int | None = None
        # False: a hub before API 1.7 (no crash records).
        self.crash_api = True

    def system(self) -> dict[str, Any]:
        if not self.crash_api:
            return {"version": "tbr-hub 0.4.4", "uptime_s": 30, "reset_reason": 1}
        return {
            "version": "tbr-hub 0.4.5",
            "uptime_s": 30,
            "reset_reason": 4,
            "crash": {
                "crashed": True,
                "reset": "panic",
                "records": len(self.records),
                "unacked": sum(not r["acked"] for r in self.records),
            },
        }

    async def _answer(self, ws, subs, req: dict[str, Any]) -> None:
        kind = req.get("type")

        async def ok(result: Any) -> None:
            await ws.send_json(
                {"type": "result", "id": req["id"], "success": True, "result": result}
            )

        async def err(code: str, message: str) -> None:
            await ws.send_json(
                {
                    "type": "result",
                    "id": req["id"],
                    "success": False,
                    "error": {"code": code, "message": message},
                }
            )

        if kind == "hub/system":
            await ok(self.system())
        elif kind.startswith("hub/crash") and not self.crash_api:
            await super()._answer(ws, subs, req)
        elif kind == "hub/crash":
            dump = None
            if self.dump is not None:
                dump = {
                    "size": len(self.dump),
                    "checksum": "1234abcd",
                    "record": self.dump_record,
                    "mismatch": self.dump_record is None,
                }
            records = list(reversed(self.records))
            if "record" in req:
                records = [{**r, "log": LOG} for r in records if r["id"] == req["record"]]
                if not records:
                    await err("not_found", f"no crash record {req['record']}")
                    return
            await ok({"records": records, "coredump": dump, "firmware": None})
        elif kind == "hub/crash/coredump":
            at, n = req.get("offset", 0), req.get("length", 4096)
            if self.dump_fails_at is not None and at >= self.dump_fails_at:
                await err("failed", "flash read: error 258")
                return
            piece = self.dump[at : at + n]
            await ok(
                {
                    "offset": at,
                    "size": len(self.dump),
                    "data": base64.b64encode(piece).decode(),
                    "done": at + len(piece) >= len(self.dump),
                    "record": self.dump_record,
                }
            )
        elif kind == "hub/crash/ack":
            n = 0
            for r in self.records:
                if not r["acked"] and req.get("record") in (None, r["id"]):
                    r["acked"] = True
                    n += 1
            await ok({"acked": n})
        else:
            await super()._answer(ws, subs, req)


@pytest.fixture
async def fake_hub() -> AsyncGenerator[CrashHub]:
    hub = CrashHub()
    await hub.start()
    yield hub
    await hub.stop()


@pytest.fixture(autouse=True)
def crash_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The saved reports in the test's own directory."""
    root = tmp_path / "crash"
    monkeypatch.setattr(crash, "CRASH_DIR", (str(root),))
    return root


def read(path: str) -> bytes:
    return Path(path).read_bytes()


def issue(hass: HomeAssistant, entry: MockConfigEntry, rid: int) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, f"crash_report_{entry.entry_id}_{rid}")


async def setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert await async_setup_component(hass, "repairs", {})


async def test_an_unseen_crash_is_a_repair_issue_its_flow_saves_reports_and_acks(
    hass: HomeAssistant, fake_hub: CrashHub, config_entry: MockConfigEntry, crash_dir: Path
) -> None:
    events = async_capture_events(hass, EVENT_HUB)
    fake_hub.records = [record(1, acked=True), record(2, coredump_available=True)]
    fake_hub.dump, fake_hub.dump_record = DUMP, 2
    await setup(hass, config_entry)
    await wait_for(hass, lambda: issue(hass, config_entry, 2) is not None)
    found = issue(hass, config_entry, 2)
    assert found.is_fixable and found.is_persistent
    assert found.severity is ir.IssueSeverity.ERROR
    p = found.translation_placeholders
    assert (p["version"], p["reset"], p["task"]) == ("tbr-hub-0.4.5", "panic", "zrhp-link")
    assert p["reason"].startswith("abort() was called")
    # The report without the log (the list has none).
    assert p["report"] == crash.report_text(fake_hub.records[1])
    assert (
        p["report"].startswith("### zigbee-rs hub crash report #2")
        and "<details>" not in p["report"]
    )
    # The seen one has none; the reset reason's issue of older hubs neither.
    assert issue(hass, config_entry, 1) is None
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"hub_crash_{config_entry.entry_id}") is None
    assert [
        (e.data["type"], e.data["record"], e.data["version"])
        for e in events
        if e.data["type"] == "hub_crashed"
    ] == [("hub_crashed", 2, "tbr-hub-0.4.5")]

    manager = repairs_flow_manager(hass)
    flow = await manager.async_init(DOMAIN, data={"issue_id": found.issue_id})
    assert flow["type"] == "menu" and flow["menu_options"] == ["save", "github", "ack"]
    flow = await manager.async_configure(flow["flow_id"], {"next_step_id": "save"})
    assert flow["step_id"] == "save" and not flow["errors"]
    saved = flow["description_placeholders"]
    base = crash_dir / "zigbee_rs_hub_127_0_0_1-crash-2"
    assert saved["report_file"] == f"{base}.md"
    # The saved report has the log (`hub/crash {record}`).
    full = {**fake_hub.records[1], "log": LOG}
    assert read(saved["report_file"]).decode() == crash.report_text(full)
    assert "+3.250 WARN app: retry" in crash.report_text(full)
    assert [c["record"] for c in fake_hub.calls("hub/crash") if "record" in c] == [2]
    assert read(saved["coredump_file"]) == DUMP
    link = urlsplit(saved["download"])
    assert link.path == f"/api/zigbee_rs_hub/{config_entry.entry_id}/crash/2/coredump"
    assert "authSig" in parse_qs(link.query)
    # Back to the menu, then the GitHub link: nothing is sent.
    flow = await manager.async_configure(flow["flow_id"], {})
    assert flow["type"] == "menu"
    flow = await manager.async_configure(flow["flow_id"], {"next_step_id": "github"})
    url = flow["description_placeholders"]["url"]
    assert url.startswith(crash.GITHUB_NEW_ISSUE + "?")
    query = parse_qs(urlsplit(url).query)
    assert query["title"][0].startswith("Hub crash: tbr-hub-0.4.5, panic: abort()")
    assert query["body"][0] == crash.report_text(full)
    assert not fake_hub.calls("hub/crash/ack")
    flow = await manager.async_configure(flow["flow_id"], {})
    flow = await manager.async_configure(flow["flow_id"], {"next_step_id": "ack"})
    flow = await manager.async_configure(flow["flow_id"], {})
    assert flow["type"] == "create_entry"
    assert [c["record"] for c in fake_hub.calls("hub/crash/ack")] == [2]
    assert issue(hass, config_entry, 2) is None
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_saving_without_a_core_dump_and_failing(
    hass: HomeAssistant, fake_hub: CrashHub, config_entry: MockConfigEntry, crash_dir: Path
) -> None:
    fake_hub.records = [record(8)]
    await setup(hass, config_entry)
    await wait_for(hass, lambda: issue(hass, config_entry, 8) is not None)
    manager = repairs_flow_manager(hass)
    flow = await manager.async_init(
        DOMAIN, data={"issue_id": issue(hass, config_entry, 8).issue_id}
    )
    flow = await manager.async_configure(flow["flow_id"], {"next_step_id": "save"})
    assert flow["step_id"] == "save_report" and not flow["errors"]
    assert flow["description_placeholders"]["report_file"].endswith("-crash-8.md")
    assert "download" not in flow["description_placeholders"]
    assert not fake_hub.calls("hub/crash/coredump")
    flow = await manager.async_configure(flow["flow_id"], {})
    assert flow["type"] == "menu"
    # Cleared on the hub meanwhile: not saved, back to the menu.
    fake_hub.records = []
    flow = await manager.async_configure(flow["flow_id"], {"next_step_id": "save"})
    assert flow["step_id"] == "save_failed" and flow["errors"] == {"base": "failed"}
    assert "no crash record 8" in flow["description_placeholders"]["error"]
    flow = await manager.async_configure(flow["flow_id"], {})
    assert flow["type"] == "menu"
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_a_crash_seen_elsewhere_ends_its_issue(
    hass: HomeAssistant, fake_hub: CrashHub, config_entry: MockConfigEntry
) -> None:
    fake_hub.records = [record(3)]
    await setup(hass, config_entry)
    await wait_for(hass, lambda: issue(hass, config_entry, 3) is not None)
    # The hub's web UI marked it seen.
    fake_hub.records[0]["acked"] = True
    await fake_hub.push("network", {"topic": "crash_updated", "records": 1, "unacked": 0})
    await wait_for(hass, lambda: issue(hass, config_entry, 3) is None)
    # A new crash: a new issue; one dismissed stays dismissed after a reconnect.
    fake_hub.records.append(record(4))
    await fake_hub.push("network", {"topic": "crash_updated", "records": 2, "unacked": 1})
    await wait_for(hass, lambda: issue(hass, config_entry, 4) is not None)
    ir.async_ignore_issue(hass, DOMAIN, f"crash_report_{config_entry.entry_id}_4", True)
    connections = fake_hub.connections
    await fake_hub.drop()
    await wait_for(hass, lambda: fake_hub.connections > connections)
    await wait_for(hass, lambda: len(fake_hub.calls("hub/crash")) >= 3)
    await hass.async_block_till_done()
    assert issue(hass, config_entry, 4).dismissed_version is not None
    # The entry goes: its issues too.
    assert await hass.config_entries.async_remove(config_entry.entry_id)
    assert issue(hass, config_entry, 4) is None


async def test_core_dump_download_for_administrators(
    hass: HomeAssistant,
    fake_hub: CrashHub,
    config_entry: MockConfigEntry,
    hass_client,
    hass_read_only_access_token: str,
) -> None:
    fake_hub.records = [record(5, coredump_available=True)]
    fake_hub.dump, fake_hub.dump_record = DUMP, 5
    await setup(hass, config_entry)
    await wait_for(hass, lambda: issue(hass, config_entry, 5) is not None)
    url = f"/api/zigbee_rs_hub/{config_entry.entry_id}/crash/5/coredump"
    client = await hass_client()
    resp = await client.get(url)
    assert resp.status == 200
    assert (
        resp.headers["Content-Disposition"]
        == 'attachment; filename="zigbee_rs_hub_127_0_0_1-crash-5-coredump.elf"'
    )
    assert resp.headers["Content-Length"] == str(len(DUMP))
    assert await resp.read() == DUMP
    # A hub that fails mid-read: an error, not a truncated file.
    fake_hub.dump_fails_at = crash.CHUNK
    resp = await client.get(url)
    assert resp.status == 404
    assert "error 258" in (await resp.json())["message"]
    fake_hub.dump_fails_at = None
    # Another record's: the dump in flash is not its crash's.
    assert (await client.get(url.replace("/5/", "/4/"))).status == 404
    reader = await hass_client(hass_read_only_access_token)
    assert (await reader.get(url)).status == 401
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_save_crash_report_service(
    hass: HomeAssistant, fake_hub: CrashHub, config_entry: MockConfigEntry, crash_dir: Path
) -> None:
    fake_hub.records = [record(6), record(7)]
    await setup(hass, config_entry)
    answer = await hass.services.async_call(
        DOMAIN, "save_crash_report", {}, blocking=True, return_response=True
    )
    assert answer == {
        "record": 7,
        "report": str(crash_dir / "zigbee_rs_hub_127_0_0_1-crash-7.md"),
        "coredump": None,
    }
    answer = await hass.services.async_call(
        DOMAIN, "save_crash_report", {"record": 6}, blocking=True, return_response=True
    )
    assert read(answer["report"]).startswith(b"### zigbee-rs hub crash report #6")
    assert b"ncp: up" in read(answer["report"])
    fake_hub.records = []
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "save_crash_report", {}, blocking=True, return_response=True
        )
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_older_hubs_have_no_crash_reports(
    hass: HomeAssistant, fake_hub: CrashHub, config_entry: MockConfigEntry
) -> None:
    """A hub before API 1.7 (`hub/crash` unknown): no requests, the service refuses."""
    fake_hub.api_version, fake_hub.crash_api = "1.6", False
    await setup(hass, config_entry)
    await wait_for(hass, lambda: len(fake_hub.calls("hub/system")) >= 1)
    await hass.async_block_till_done()
    assert not fake_hub.calls("hub/crash")
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "save_crash_report", {}, blocking=True, return_response=True
        )
    await hass.config_entries.async_unload(config_entry.entry_id)


def test_the_report_names_the_build_and_how_to_decode_it() -> None:
    """As the hub's web UI writes it (crates/hub-web diag.html `crText`)."""
    text = crash.report_text(
        record(
            3, coredump={"size": 25548, "checksum": "1234abcd"}, coredump_available=True, log=LOG
        )
    )
    for want in [
        "### zigbee-rs hub crash report #3\n",
        "- **Firmware:** `tbr-hub-0.4.5`, commit `6fdd8a347586`, ELF SHA-256 `" + "ab" * 32,
        "- **Crashed:** 2025-11-30 21:00:00 UTC, 1 h 2 min after boot (boot `33977575`)",
        "- **Reset:** panic, abort",
        "- **Task:** `zrhp-link` on core 0",
        "PC 0x4037c318 A0 0x8037c2e0 SP 0x3fcb1960 EXCCAUSE 0 EXCVADDR 0x00000000",
        "- **Failed allocations:** 2, the last 4096 B (caps 0x1800) 5 s after boot",
        "- **Core dump:** 25548 B (in the hub's flash)",
        "Backtrace:\n```\n0x4037c315 0x421bd48c\n```",
        "The abort's caller (a failed `assert()` in images with silent assertions): `0x421bd48c`",
        "`zigbee-rs-hub-0.4.5-elf.tar.zst` of https://github.com/faronov/zigbee-rs-hub/releases/tag/hub-v0.4.5:",
        "xtensa-esp32s3-elf-addr2line -pfiaC -e app.elf 0x421bd48c 0x4037c315\n",
        "espcoredump.py info_corefile -c dump.elf app.elf\n",
        "<details><summary>Log before the crash</summary>\n\n```\n" + "\n".join(LOG),
    ]:
        assert want in text, f"{want!r} not in:\n{text}"
    # A Dongle Max development build: its own ELF, no core dump, no clock.
    text = crash.report_text(
        record(
            1,
            firmware={
                "version": "zrh-donglem-0.4.5",
                "commit": "abc-dirty",
                "elf_sha256": "12" * 32,
                "release": False,
            },
            time=None,
            reason="LoadProhibited",
        )
    )
    for want in ["xtensa-esp32-elf-addr2line", "the ELF of this build", "clock not set"]:
        assert want in text, text
    for unwanted in ["espcoredump", "abort's caller", "tar.zst", "<details>"]:
        assert unwanted not in text, text
    # The Linux hub's Rust panic: no registers or backtrace to decode.
    zero = "0x00000000"
    text = crash.report_text(
        record(
            2,
            firmware={
                "version": "zigbee-rs-hub-0.5.0",
                "commit": "",
                "elf_sha256": "34" * 32,
                "release": False,
            },
            reason="Rust panic",
            panic="thread 'hub-app' panicked at src/app.rs:1:1: x",
            task="hub-app",
            core=None,
            registers={"pc": zero, "a0": zero, "sp": zero, "excvaddr": zero, "exccause": 0},
            backtrace=[],
            alloc_failures=None,
        )
    )
    for want in [
        "`zigbee-rs-hub-0.5.0`",
        "- **Rust panic:** `thread 'hub-app' panicked at src/app.rs:1:1: x`",
        "- **Task:** `hub-app`\n",
    ]:
        assert want in text, text
    for unwanted in ["Registers", "Backtrace", "addr2line", "Decode"]:
        assert unwanted not in text, text


def test_the_github_link_fits_a_url() -> None:
    long = record(9, reason="x" * 3000, log=["line"] * 2000)
    url = crash.github_url(long)
    assert len(url) <= crash.URL_MAX
    body = parse_qs(urlsplit(url).query)["body"][0]
    assert "<details>" not in body and "in the saved report" in body
    long = record(9, reason="y" * 20_000)
    url = crash.github_url(long)
    assert len(url) <= crash.URL_MAX
    assert parse_qs(urlsplit(url).query)["body"][0].endswith(
        "(Cut: the whole report is in the saved file.)"
    )
