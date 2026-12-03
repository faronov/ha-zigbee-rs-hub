"""Firmware of the hub and of its NCP: GitHub releases, self-update, MG24 flash."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.zigbee_rs_hub import firmware
from custom_components.zigbee_rs_hub.const import CONF_REPLACE_STOCK, DOMAIN
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from .fake_hub import FakeHub
from .fake_maintenance import FakeGithub, hub_manifest
from .test_init import wait_for

HUB_REPO = "faronov/zigbee-rs-hub"
NCP_REPO = "faronov/zigbee-rs"
APP = bytes(range(256)) * 64 + b"tail"
GBL = b"GBL3" + bytes(range(200)) * 50
NV_CLEAR = b"GBL3" + b"\xff" * 300
# The ncp-v0.1.3 release's manifest (trimmed to one ESP32 board).
NCP_MANIFEST = Path(__file__).parent / "fixtures" / "ncp-v0.1.3-release-manifest.json"


@pytest.fixture(autouse=True)
def fast_flash(monkeypatch: pytest.MonkeyPatch) -> None:
    """Poll the NCP flash quickly."""
    monkeypatch.setattr(firmware, "FLASH_POLL", 0.01)
    monkeypatch.setattr(firmware, "UPDATER_POLL", 0.01)


@pytest.fixture
async def github(monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[FakeGithub]:
    """A local GitHub API in place of api.github.com."""
    server = FakeGithub()
    await server.start()
    monkeypatch.setattr(firmware, "GITHUB_API", server.base_url)
    yield server
    await server.stop()


def publish_hub(github: FakeGithub, version: str = "0.4.2", app: bytes = APP) -> dict[str, Any]:
    manifest = hub_manifest(version, app)
    return github.add(
        HUB_REPO,
        f"hub-v{version}",
        {
            "release-manifest.json": json.dumps(manifest).encode(),
            f"zrh-donglem-{version}-app.bin": app,
            f"zrh-donglem-{version}-devtools-app.bin": b"dev",
            "tbr-hub.bin": b"s3",
            f"zigbee-rs-hub-{version}-thread-br-s3-hub-4mb-opi-app.bin": app,
            f"zrh-lite-{version}-app.bin": b"lite-zrhp",
            f"zrh-lite-znp-{version}-app.bin": app,
        },
        body="### Fixes\n- a fix",
    )


def ncp_manifest(version: str = "0.1.3", dongle: bool = True) -> dict[str, Any]:
    """The real release manifest for `version`, its MG24 images the fakes' (GBL, NV_CLEAR)."""
    manifest = json.loads(NCP_MANIFEST.read_text())
    manifest |= {"tag": f"ncp-v{version}", "version": version, "prerelease": "-" in version}
    images = []
    for image in manifest["gecko_images"]:
        if image["kind"] == "application":
            if not dongle:
                continue
            image["app_version"] = version
        data = GBL if image["kind"] == "application" else NV_CLEAR
        image["file"] |= {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        images.append(image)
    manifest["gecko_images"] = images
    return manifest


def publish_ncp(
    github: FakeGithub, version: str = "0.1.3", dongle: bool = True, prerelease: bool = False
) -> None:
    manifest = ncp_manifest(version, dongle)
    files = {
        image["file"]["name"]: GBL if image["kind"] == "application" else NV_CLEAR
        for image in manifest["gecko_images"]
    }
    github.add(
        NCP_REPO,
        f"ncp-v{version}",
        {"release-manifest.json": json.dumps(manifest).encode(), **files},
        body="NCP notes",
        prerelease=prerelease,
    )


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await async_setup_component(hass, "homeassistant", {})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _entity(hass: HomeAssistant, entry: MockConfigEntry, key: str) -> str | None:
    return er.async_get(hass).async_get_entity_id("update", DOMAIN, f"{entry.entry_id}_{key}")


async def _check(hass: HomeAssistant, entity_id: str) -> Any:
    await hass.services.async_call(
        "homeassistant", "update_entity", {"entity_id": entity_id}, blocking=True
    )
    return hass.states.get(entity_id)


async def _install(hass: HomeAssistant, entity_id: str, **data: Any) -> None:
    await hass.services.async_call(
        "update", "install", {"entity_id": entity_id, **data}, blocking=True
    )


def test_release_helpers() -> None:
    assert firmware.version_of("EmberZNet 7.4.5.0 build 397") == "7.4.5.0"
    assert firmware.version_of("zigbee-rs 0.1.3") == "0.1.3"
    assert firmware.version_of(None) is None
    # The zigbee-rs NCP's pre-releases keep their suffix.
    assert firmware.version_of("0.1.4-rc.1", pre_release=True) == "0.1.4-rc.1"
    assert firmware.version_of("zigbee-rs 0.1.3", pre_release=True) == "0.1.3"
    assert firmware.version_of("0.1.4-rc.1") == "0.1.4"
    assert firmware.image_family("zrh-donglem-0.4.1") == "zrh-donglem"
    assert firmware.image_family("tbr-hub 0.4.1") == "tbr-hub"
    assert firmware.image_family("hubctl") is None
    manifest = hub_manifest("0.4.2", APP)
    pick = firmware.pick_hub_board
    assert pick(manifest, "zrh-donglem", False, "quad")["id"] == "sonoff-dongle-max"
    assert pick(manifest, "zrh-donglem", True, None)["id"] == "sonoff-dongle-max-devtools"
    assert pick(manifest, "zrh-donglem", False, "octal") is None
    assert pick(manifest, "unknown", False, None) is None
    # The board firmware/status names (the safeboot layout), whatever the family.
    assert pick(manifest, "tbr-hub", False, "octal", "thread-br-s3-hub-4mb-opi")["id"] == (
        "thread-br-s3-hub-4mb-opi"
    )
    assert pick(manifest, "tbr-hub", False, "octal", "thread-br-s3-hub-4mb") is None
    # The lite edition's two images: by the board id, else by the image family.
    assert pick(manifest, "zrh-lite-znp", False, "none", "hmg01-plus-znp")["id"] == "hmg01-plus-znp"
    assert pick(manifest, "zrh-lite", False, "none")["id"] == "hmg01-plus"


def test_pick_h2_image() -> None:
    def board(board_id: str, name: str) -> dict[str, Any]:
        app = {"name": name, "size": 761200, "sha256": "4f" * 32, "offset": 65536}
        return {"id": board_id, "chip": "esp32h2", "app_version": "0.1.6", "files": {"app": app}}

    manifest = {
        "boards": [
            board("esp32c6-devkit-ncp", "zrhp-ncp-c6-usj-0.1.6-app.bin"),
            board("thread-br-h2-ncp", "zrhp-ncp-h2-br-0.1.6-app.bin"),
            board("esp32h2-devkit-ncp", "zrhp-ncp-h2-usj-0.1.6-app.bin"),
        ],
        "gecko_images": [],
    }
    assert firmware.pick_h2_image(manifest) == {
        "name": "zrhp-ncp-h2-br-0.1.6-app.bin",
        "size": 761200,
        "sha256": "4f" * 32,
        "board": "thread-br-h2-ncp",
        "version": "0.1.6",
    }
    assert firmware.pick_h2_image({"boards": manifest["boards"][:1]}) is None


def test_pick_ncp_image_from_the_real_manifest() -> None:
    real = json.loads(NCP_MANIFEST.read_text())
    assert firmware.pick_ncp_image(real) == {
        "name": "efr32mg24-ncp-sonoff-dongle-m.gbl",
        "size": 462224,
        "sha256": "3639d8ea73e2e450fc0e441a1d1623ee2fe057f441931e856f93ae00498aa5cb",
        "board": "sonoff-dongle-m-mg24-ncp",
        "version": "0.1.3",
    }
    # The NV clear (it erases the network) is never picked.
    nv_only = {
        **real,
        "gecko_images": [g for g in real["gecko_images"] if g["kind"] != "application"],
    }
    assert firmware.pick_ncp_image(nv_only) is None
    app = next(g for g in real["gecko_images"] if g["kind"] == "application")
    for other in ({"kind": "maintenance"}, {"chip_family": "EFR32MG21"}, {"id": "other-mg24-ncp"}):
        assert firmware.pick_ncp_image({"gecko_images": [{**app, **other}]}) is None
    # Two candidates: none.
    assert firmware.pick_ncp_image({"gecko_images": [app, app]}) is None
    # Boards (the ESP32 NCPs) are never an MG24 image.
    assert firmware.pick_ncp_image({"boards": real["boards"]}) is None


async def test_no_firmware_entities_without_the_updaters(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, github: FakeGithub
) -> None:
    # The ESP32-S3 hub: backups, no self-update, no NCP updater.
    fake_hub.maint.maintenance = ["diagnostics", "backup", "restore", "wifi"]
    await _setup(hass, config_entry)
    assert _entity(hass, config_entry, "hub_firmware") is None
    assert _entity(hass, config_entry, "ncp_firmware") is None
    await hass.config_entries.async_unload(config_entry.entry_id)
    assert not github.requests


async def test_hub_firmware_update(
    hass: HomeAssistant,
    fake_hub: FakeHub,
    config_entry: MockConfigEntry,
    github: FakeGithub,
    hass_ws_client,
) -> None:
    fake_hub.maint.dongle("0.4.1")
    publish_hub(github, "0.4.0")
    publish_hub(github, "0.4.2")
    # A pre-release and another product's tag are not offered.
    github.add(HUB_REPO, "hub-v0.5.0", {}, prerelease=True)
    github.add(HUB_REPO, "definitions-v9.0", {})
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    assert entity_id is not None
    assert hass.states.get(entity_id).attributes["installed_version"] == "0.4.1"

    st = await _check(hass, entity_id)
    assert st.state == STATE_ON
    assert st.attributes["latest_version"] == "0.4.2"
    assert st.attributes["title"] == "zigbee-rs hub"
    assert "zrh-donglem-0.4.2-app.bin" in st.attributes["release_summary"]
    assert st.attributes["release_url"].endswith("/hub-v0.4.2")
    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": "update/release_notes", "entity_id": entity_id})
    assert (await client.receive_json())["result"] == "### Fixes\n- a fix"

    await _install(hass, entity_id, backup=True)
    assert fake_hub.maint.fw_written == APP
    begin = fake_hub.calls("firmware/begin")[0]
    assert begin["size"] == len(APP)
    assert begin["sha256"] == hashlib.sha256(APP).hexdigest()
    assert begin["replace_stock"] is False
    assert len(fake_hub.calls("firmware/chunk")) == 5
    assert all(len(c["data"]) <= 5464 for c in fake_hub.calls("firmware/chunk"))
    assert fake_hub.maint.reboots == 1
    assert [b["reason"] for b in config_entry.runtime_data.backups.backups] == ["before_hub_update"]
    st = hass.states.get(entity_id)
    assert st.state == STATE_OFF
    assert st.attributes["installed_version"] == "0.4.2"
    assert st.attributes["in_progress"] is False
    assert "get hub-v0.4.2/zrh-donglem-0.4.2-app.bin" in github.requests
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_hub_firmware_update_through_the_updater(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, github: FakeGithub
) -> None:
    # The Thread BR S3 on the safeboot layout: its updater takes the image.
    fake_hub.maint.s3_safeboot("0.5.0")
    fake_hub.maint.fw_image_version = "tbr-hub-0.5.1"
    publish_hub(github, "0.5.1")
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    assert entity_id is not None
    st = await _check(hass, entity_id)
    assert (st.state, st.attributes["latest_version"]) == (STATE_ON, "0.5.1")
    assert "thread-br-s3-hub-4mb-opi-app.bin" in st.attributes["release_summary"]

    # While the updater has the image the hub is away: the entity stays
    # available, its install in progress.
    seen: list[State | None] = []

    async def while_away() -> None:
        hub = config_entry.runtime_data
        changed = asyncio.Event()
        unsub = hub.add_hub_listener(changed.set)
        try:
            async with asyncio.timeout(5):
                while hub.connected:
                    await changed.wait()
                    changed.clear()
        finally:
            unsub()
        seen.append(hass.states.get(entity_id))

    fake_hub.maint.on_updater_upload = while_away
    await _install(hass, entity_id, backup=True)
    assert seen[0] is not None
    assert seen[0].state != STATE_UNAVAILABLE
    assert seen[0].attributes["in_progress"] is True
    assert fake_hub.calls("firmware/safeboot")[0]["for"] == "upload"
    assert not fake_hub.calls("firmware/begin")
    assert fake_hub.maint.updater_written == APP
    headers = fake_hub.maint.updater_headers
    assert headers["Authorization"] == f"Bearer {fake_hub.token}"
    assert headers["X-Image-Sha256"] == hashlib.sha256(APP).hexdigest()
    assert [b["reason"] for b in config_entry.runtime_data.backups.backups] == ["before_hub_update"]
    st = hass.states.get(entity_id)
    assert (st.state, st.attributes["installed_version"]) == (STATE_OFF, "0.5.1")
    assert st.attributes["in_progress"] is False
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_lite_hub_update_through_its_updater(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, github: FakeGithub
) -> None:
    # The lite edition (HMG-01 Plus) on its safeboot table, the ZNP image: the
    # release's entry firmware/status names, through the updater as on the S3.
    fake_hub.maint.lite_safeboot("0.5.0")
    fake_hub.maint.fw_image_version = "zrh-lite-znp-0.5.1"
    publish_hub(github, "0.5.1")
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    assert entity_id is not None
    assert _entity(hass, config_entry, "ncp_firmware") is None
    st = await _check(hass, entity_id)
    assert (st.state, st.attributes["latest_version"]) == (STATE_ON, "0.5.1")
    assert "zrh-lite-znp-0.5.1-app.bin" in st.attributes["release_summary"]
    await _install(hass, entity_id)
    assert fake_hub.calls("firmware/safeboot")[0]["for"] == "upload"
    assert not fake_hub.calls("firmware/begin")
    # The ZNP image, not zrh-lite's.
    assert fake_hub.maint.updater_written == APP
    assert "get hub-v0.5.1/zrh-lite-znp-0.5.1-app.bin" in github.requests
    st = hass.states.get(entity_id)
    assert (st.state, st.attributes["installed_version"]) == (STATE_OFF, "0.5.1")
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_the_updater_refusing_an_image_is_an_error(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, github: FakeGithub
) -> None:
    fake_hub.maint.s3_safeboot("0.5.0")
    fake_hub.maint.updater_refuse = "built for quad PSRAM; this board has octal PSRAM"
    publish_hub(github, "0.5.1")
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    await _check(hass, entity_id)
    with pytest.raises(HomeAssistantError, match="octal PSRAM"):
        await _install(hass, entity_id)
    assert fake_hub.maint.updater_written is None
    # The updater waits (10 minutes) for another image: the hub is away, and
    # with no install in progress the entity is unavailable.
    assert fake_hub.maint.updater["state"] == "failed"
    assert hass.states.get(entity_id).state == STATE_UNAVAILABLE
    # The hub back: available, nothing in progress.
    fake_hub.maint.updater = None
    await wait_for(hass, lambda: config_entry.runtime_data.connected)
    await hass.async_block_till_done()
    st = hass.states.get(entity_id)
    assert st.state != STATE_UNAVAILABLE
    assert st.attributes["in_progress"] is False
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_the_first_update_of_a_dongle_needs_the_option(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, github: FakeGithub
) -> None:
    fake_hub.maint.dongle("0.4.1")
    fake_hub.maint.firmware |= {"replaces_stock": True, "target_holds": "Dongle-M 1.0.7"}
    publish_hub(github)
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    st = await _check(hass, entity_id)
    assert "SONOFF" in st.attributes["release_summary"]
    with pytest.raises(HomeAssistantError, match="SONOFF's firmware"):
        await _install(hass, entity_id)
    assert not fake_hub.calls("firmware/begin")

    flow = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert flow["menu_options"] == [
        "time_zone",
        "backups",
        "device_pictures",
        "catalog",
        "hub_firmware",
    ]
    flow = await hass.config_entries.options.async_configure(
        flow["flow_id"], {"next_step_id": "hub_firmware"}
    )
    assert flow["step_id"] == "hub_firmware"
    await hass.config_entries.options.async_configure(flow["flow_id"], {CONF_REPLACE_STOCK: True})
    await hass.async_block_till_done()
    assert config_entry.options[CONF_REPLACE_STOCK] is True
    await _install(hass, entity_id)
    assert fake_hub.calls("firmware/begin")[0]["replace_stock"] is True
    await wait_for(hass, lambda: hass.states.get(entity_id).state == STATE_OFF)
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_a_damaged_download_is_not_uploaded(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, github: FakeGithub
) -> None:
    fake_hub.maint.dongle("0.4.1")
    rel = publish_hub(github)
    rel["_files"]["zrh-donglem-0.4.2-app.bin"] = APP[:-1] + b"X"
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    await _check(hass, entity_id)
    with pytest.raises(HomeAssistantError, match="SHA-256 differs"):
        await _install(hass, entity_id)
    assert not fake_hub.calls("firmware/begin")
    assert fake_hub.maint.reboots == 0
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_a_stalled_upload_does_not_block_the_next_install(
    hass: HomeAssistant,
    fake_hub: FakeHub,
    config_entry: MockConfigEntry,
    github: FakeGithub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(firmware, "STALE_UPLOAD", 0.1)
    monkeypatch.setattr(firmware, "STALE_POLL", 0.02)
    fake_hub.maint.dongle("0.4.1")
    publish_hub(github)
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    await _check(hass, entity_id)
    hub = config_entry.runtime_data

    # The connection drops during the upload: the abort cannot reach the
    # hub, whose upload stays `uploading`.
    fake_hub.maint.fw_drop_at_chunk = 2
    with pytest.raises(HomeAssistantError):
        await _install(hass, entity_id)
    assert fake_hub.maint.firmware["state"] == "uploading"
    await wait_for(hass, lambda: hub.connected)

    # Another client's upload that goes on is not taken over.
    fake_hub.maint.fw_advancing = True
    with pytest.raises(HomeAssistantError, match="another firmware upload"):
        await _install(hass, entity_id)
    assert len(fake_hub.calls("firmware/begin")) == 1
    fake_hub.maint.fw_advancing = False

    # The dropped one (`written` does not move) is aborted, and the install goes ahead.
    await _install(hass, entity_id)
    assert fake_hub.calls("firmware/abort")
    assert fake_hub.maint.fw_written == APP
    await wait_for(hass, lambda: hass.states.get(entity_id).state == STATE_OFF)
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_a_cancelled_install_aborts_the_upload(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, github: FakeGithub
) -> None:
    fake_hub.maint.dongle("0.4.1")
    publish_hub(github)
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    await _check(hass, entity_id)
    entity = hass.data["entity_components"]["update"].get_entity(entity_id)
    fake_hub.maint.fw_stall_at_chunk = 1
    # Not a task of hass's: `async_block_till_done` would wait for it.
    task = asyncio.create_task(entity.async_install_with_progress(None, False))
    async with asyncio.timeout(5):
        await fake_hub.maint.fw_stalled.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await wait_for(hass, lambda: fake_hub.maint.firmware["state"] == "idle")
    assert fake_hub.calls("firmware/abort")
    assert hass.states.get(entity_id).attributes["in_progress"] is False
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_ncp_pre_releases(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, github: FakeGithub
) -> None:
    fake_hub.maint.dongle()
    # A release candidate runs (the NCP reports its version verbatim): the
    # final release is newer.
    fake_hub.network["ncp"]["fw"] = "0.1.4-rc.1"
    publish_ncp(github, "0.1.3")
    publish_ncp(github, "0.1.4-rc.1", prerelease=True)
    publish_ncp(github, "0.1.4")
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "ncp_firmware")
    st = await _check(hass, entity_id)
    assert st.attributes["installed_version"] == "0.1.4-rc.1"
    assert st.attributes["latest_version"] == "0.1.4"
    assert st.state == STATE_ON

    # The final release runs: a newer release candidate is not offered.
    publish_ncp(github, "0.1.5-rc.1", prerelease=True)
    fake_hub.network["ncp"]["fw"] = "0.1.4"
    await config_entry.runtime_data.async_refresh_network()
    st = await _check(hass, entity_id)
    assert st.attributes["installed_version"] == "0.1.4"
    assert st.attributes["latest_version"] == "0.1.4"
    assert st.state == STATE_OFF
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_ncp_update_from_a_release(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, github: FakeGithub
) -> None:
    fake_hub.maint.dongle()
    fake_hub.network["ncp"]["fw"] = "0.1.2"
    publish_ncp(github, "0.1.3")
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "ncp_firmware")
    assert entity_id is not None
    st = await _check(hass, entity_id)
    assert st.state == STATE_ON
    assert st.attributes["installed_version"] == "0.1.2"
    assert st.attributes["latest_version"] == "0.1.3"
    assert st.attributes["title"] == "zigbee-rs NCP"

    assert "efr32mg24-ncp-sonoff-dongle-m.gbl" in st.attributes["release_summary"]

    await _install(hass, entity_id)
    assert fake_hub.maint.ncp_flashed == GBL
    assert fake_hub.maint.ncp_start == {"foreign": False, "force": False, "restore": True}
    assert "get ncp-v0.1.3/efr32mg24-nv-clear.gbl" not in github.requests
    reasons = [b["reason"] for b in config_entry.runtime_data.backups.backups]
    assert reasons == ["before_ncp_update"]
    await wait_for(hass, lambda: hass.states.get(entity_id).state == STATE_OFF)
    assert hass.states.get(entity_id).attributes["installed_version"] == "0.1.3"
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_h2_ncp_update_from_a_release(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, github: FakeGithub
) -> None:
    # The Thread BR S3's H2: the release's thread-br-h2-ncp app image.
    fake_hub.maint.s3_safeboot("0.5.0")
    fake_hub.maint.ncp_fw = "0.1.6"
    fake_hub.network["ncp"]["fw"] = "0.1.5"
    h2_app = b"\xe9" + bytes(range(100)) * 40
    name = "zrhp-ncp-h2-br-0.1.6-app.bin"
    app = {"name": name, "size": len(h2_app), "sha256": hashlib.sha256(h2_app).hexdigest()}
    manifest = {
        "schema": 1,
        "tag": "ncp-v0.1.6",
        "version": "0.1.6",
        "boards": [{"id": "thread-br-h2-ncp", "app_version": "0.1.6", "files": {"app": app}}],
        "gecko_images": [],
    }
    github.add(
        NCP_REPO,
        "ncp-v0.1.6",
        {"release-manifest.json": json.dumps(manifest).encode(), name: h2_app},
    )
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "ncp_firmware")
    st = await _check(hass, entity_id)
    assert (st.state, st.attributes["latest_version"]) == (STATE_ON, "0.1.6")
    assert name in st.attributes["release_summary"]
    await _install(hass, entity_id)
    assert fake_hub.maint.ncp_flashed == h2_app
    await wait_for(hass, lambda: hass.states.get(entity_id).state == STATE_OFF)
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_ncp_entity_without_a_dongle_image_or_on_emberznet(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, github: FakeGithub
) -> None:
    fake_hub.maint.dongle()
    fake_hub.network["ncp"]["fw"] = "0.1.2"
    publish_ncp(github, "0.1.3", dongle=False)
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "ncp_firmware")
    st = await _check(hass, entity_id)
    assert st.state == STATE_OFF
    assert "ncp_update" in st.attributes["release_summary"]
    with pytest.raises(HomeAssistantError, match="No update available"):
        await _install(hass, entity_id)

    # SONOFF's EmberZNet: the zigbee-rs NCP is a switch, not an update.
    publish_ncp(github, "0.1.4")
    fake_hub.maint.ncp_backend = "ezsp"
    fake_hub.network["ncp"]["fw"] = "EmberZNet 7.4.5.0 build 397"
    connections = fake_hub.connections
    await fake_hub.drop()
    await wait_for(
        hass,
        lambda: fake_hub.connections > connections and config_entry.runtime_data.connected,
    )
    st = await _check(hass, entity_id)
    assert st.state == STATE_OFF
    assert st.attributes["installed_version"] == "7.4.5.0"
    assert st.attributes["title"] == "EmberZNet"
    assert "not an update" in st.attributes["release_summary"]
    assert not fake_hub.calls("ncp/update/begin")
    await hass.config_entries.async_unload(config_entry.entry_id)


async def _ncp_update(hass: HomeAssistant, **data: Any) -> dict[str, Any]:
    return await hass.services.async_call(
        DOMAIN, "ncp_update", data, blocking=True, return_response=True
    )


async def test_ncp_update_service(
    hass: HomeAssistant,
    fake_hub: FakeHub,
    config_entry: MockConfigEntry,
    github: FakeGithub,
    tmp_path: Path,
) -> None:
    fake_hub.maint.dongle()
    image = tmp_path / "stock.gbl"
    image.write_bytes(GBL)
    await _setup(hass, config_entry)
    with pytest.raises(ServiceValidationError, match="outside"):
        await _ncp_update(hass, path=str(image), upload_only=True)
    hass.config.allowlist_external_dirs = {str(tmp_path)}

    # Upload only: the hub checks the image; nothing is flashed.
    res = await _ncp_update(hass, path=str(image), upload_only=True)
    assert res["image"]["kind"] == "zrhp"
    assert res["flashed"] is False
    assert res["sha256"] == hashlib.sha256(GBL).hexdigest()
    assert not fake_hub.calls("ncp/update/start")

    with pytest.raises(ServiceValidationError, match="confirm"):
        await _ncp_update(hass, path=str(image))
    with pytest.raises(ServiceValidationError, match="SHA-256"):
        await _ncp_update(hass, path=str(image), confirm=True, sha256="0" * 64)

    # SONOFF's EmberZNet image: only with foreign.
    fake_hub.maint.ncp_kind = "other"
    with pytest.raises(ServiceValidationError, match="foreign"):
        await _ncp_update(hass, path=str(image), confirm=True)
    assert not fake_hub.calls("ncp/update/start")

    # No fresh backup: refused unless force.
    fake_hub.maint.backup_error = ("failed", "the NCP did not answer")
    with pytest.raises(HomeAssistantError, match="no fresh backup"):
        await _ncp_update(hass, path=str(image), confirm=True, foreign=True)
    assert not fake_hub.calls("ncp/update/start")
    fake_hub.maint.backup_error = None

    # From a URL.
    rel = github.add("someone/gbls", "v1", {"stock.gbl": GBL})
    url = rel["assets"][0]["browser_download_url"]
    res = await _ncp_update(hass, url=url, confirm=True, foreign=True, restore=False)
    assert res["flashed"] is True
    assert res["update"]["phase"] == "done"
    assert fake_hub.maint.ncp_flashed == GBL
    assert fake_hub.maint.ncp_start == {"foreign": True, "force": False, "restore": False}
    await wait_for(hass, lambda: config_entry.runtime_data.connected)

    # Flashed, but the network did not go back onto the new firmware.
    fake_hub.maint.ncp_restore = "failed"
    with pytest.raises(HomeAssistantError, match="another coordinator IEEE"):
        await _ncp_update(hass, path=str(image), confirm=True, foreign=True)
    await wait_for(hass, lambda: config_entry.runtime_data.connected)

    fake_hub.maint.ncp_fail = True
    with pytest.raises(HomeAssistantError, match="no bootloader menu"):
        await _ncp_update(hass, path=str(image), confirm=True, foreign=True)
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_ncp_update_needs_the_updater(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, tmp_path: Path
) -> None:
    await _setup(hass, config_entry)
    with pytest.raises(ServiceValidationError, match="no NCP updater"):
        await _ncp_update(hass, url="http://127.0.0.1:1/x.gbl", confirm=True)
    await hass.config_entries.async_unload(config_entry.entry_id)
