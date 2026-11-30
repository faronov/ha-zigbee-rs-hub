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
    return {
        "id": rid,
        "acked": False,
        "reset": "panic",
        "kind": "abort",
        "reason": "abort() was called at PC 0x421bd48c on core 0",
        "panic": None,
        "firmware": {"version": "tbr-hub-0.4.5", "commit": "6fdd8a34", "elf_sha256": "ab" * 32},
        "time": 1_764_536_400,
        "task": "zrhp-link",
        "coredump_available": False,
        "report": f"### zigbee-rs hub crash report #{rid}\n\n- **Firmware:** `tbr-hub-0.4.5`\n",
        **extra,
    }


class CrashHub(FakeHub):
    """The fake hub with `hub/system` and the crash records."""

    def __init__(self) -> None:
        super().__init__()
        self.api_version = "1.7"
        self.records: list[dict[str, Any]] = []
        self.dump: bytes | None = None
        self.dump_record: int | None = None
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

        if kind == "hub/system":
            await ok(self.system())
        elif kind.startswith("hub/crash") and not self.crash_api:
            await super()._answer(ws, subs, req)
        elif kind == "hub/crash":
            dump = None
            if self.dump is not None:
                dump = {
                    "size": len(self.dump),
                    "elf_sha256": "ababababa",
                    "record": self.dump_record,
                }
            await ok({"records": list(reversed(self.records)), "coredump": dump})
        elif kind == "hub/crash/coredump":
            at, n = req.get("offset", 0), req.get("length", 4096)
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
    assert p["reason"].startswith("abort() was called") and p["report"].startswith(
        "### zigbee-rs hub crash report #2"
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
    assert read(saved["report_file"]).decode() == fake_hub.records[1]["report"]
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
    assert query["body"][0] == fake_hub.records[1]["report"]
    assert not fake_hub.calls("hub/crash/ack")
    flow = await manager.async_configure(flow["flow_id"], {})
    flow = await manager.async_configure(flow["flow_id"], {"next_step_id": "ack"})
    flow = await manager.async_configure(flow["flow_id"], {})
    assert flow["type"] == "create_entry"
    assert [c["record"] for c in fake_hub.calls("hub/crash/ack")] == [2]
    assert issue(hass, config_entry, 2) is None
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
    assert await resp.read() == DUMP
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


def test_the_github_link_fits_a_url() -> None:
    long = record(9)
    long["report"] = (
        "### report\n"
        + "x" * 3000
        + "\n<details><summary>Log</summary>\n\n"
        + "line\n" * 2000
        + "</details>\n"
    )
    url = crash.github_url(long)
    assert len(url) <= crash.URL_MAX
    body = parse_qs(urlsplit(url).query)["body"][0]
    assert "<details>" not in body and "in the saved report" in body
    long["report"] = "y" * 20_000
    url = crash.github_url(long)
    assert len(url) <= crash.URL_MAX
    assert parse_qs(urlsplit(url).query)["body"][0].endswith(
        "(Cut: the whole report is in the saved file.)"
    )
