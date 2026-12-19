"""Firmware of the hub and of its NCP: GitHub releases, self-update, MG24 flash."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncGenerator
import hashlib
import json
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.zigbee_rs_hub import firmware, release_keys as release_keys_module
from custom_components.zigbee_rs_hub.const import CONF_REPLACE_STOCK, DOMAIN
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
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


@pytest.fixture(autouse=True)
def no_release_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """The update mechanics are tested on unsigned fake releases: no anchors unless a test asks for them
    (`release_keys`, `shipped_keys`)."""
    monkeypatch.setattr(firmware, "RELEASE_KEYS", ())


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
        "role": "app",
        "version": "0.1.6",
        "parts": [],
    }
    assert firmware.pick_h2_image({"boards": manifest["boards"][:1]}) is None
    # The ZBBridge-PR2's 2 MB H2: its own board, never the Thread BR board's image.
    pr2 = "sonoff-zbbridge-pr2-h2-ncp"
    assert firmware.pick_h2_image(manifest, pr2) is None
    manifest["boards"].append(board(pr2, "zrhp-ncp-h2-pr2-0.1.6-app.bin"))
    assert firmware.pick_h2_image(manifest, pr2)["name"] == "zrhp-ncp-h2-pr2-0.1.6-app.bin"
    assert firmware.h2_release_board({"release_board": pr2}) == pr2
    assert firmware.h2_release_board({}) == "thread-br-h2-ncp"
    assert firmware.h2_release_board(None) == "thread-br-h2-ncp"


def test_pick_ncp_image_from_the_real_manifest() -> None:
    real = json.loads(NCP_MANIFEST.read_text())
    assert firmware.pick_ncp_image(real) == {
        "name": "efr32mg24-ncp-sonoff-dongle-m.gbl",
        "size": 462224,
        "sha256": "3639d8ea73e2e450fc0e441a1d1623ee2fe057f441931e856f93ae00498aa5cb",
        "board": "sonoff-dongle-m-mg24-ncp",
        "role": "file",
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


async def test_an_h2_update_takes_the_whole_image_set(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, github: FakeGithub
) -> None:
    # A release with the bootloader, the partition table and otadata: all go
    # up after the app (hub API 1.15 refuses an app alone when the layout
    # changes, e.g. a 2 MB H2 that ran the 4 MB build).
    fake_hub.maint.s3_safeboot("0.5.0")
    fake_hub.maint.ncp_fw = "0.1.11"
    fake_hub.network["ncp"]["fw"] = "0.1.10"
    files = {
        "app": ("zrhp-ncp-h2-br-2mb-0.1.11-app.bin", b"\xe9" + bytes(range(100)) * 40),
        "bootloader": ("zrhp-ncp-h2-br-2mb-0.1.11-bootloader.bin", b"\xe9" + b"b" * 3000),
        "partition_table": (
            "zrhp-ncp-h2-br-2mb-0.1.11-partition-table.bin",
            b"\xaa\x50" + b"t" * 3070,
        ),
        "otadata": ("zrhp-ncp-h2-br-2mb-0.1.11-otadata-blank.bin", b"\xff" * 8192),
    }
    entry = {
        role: {"name": n, "size": len(d), "sha256": hashlib.sha256(d).hexdigest()}
        for role, (n, d) in files.items()
    }
    manifest = {
        "schema": 1,
        "tag": "ncp-v0.1.11",
        "version": "0.1.11",
        "boards": [{"id": "thread-br-h2-ncp", "app_version": "0.1.11", "files": entry}],
        "gecko_images": [],
    }
    github.add(
        NCP_REPO,
        "ncp-v0.1.11",
        {"release-manifest.json": json.dumps(manifest).encode()} | dict(files.values()),
    )
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "ncp_firmware")
    st = await _check(hass, entity_id)
    assert (st.state, st.attributes["latest_version"]) == (STATE_ON, "0.1.11")
    await _install(hass, entity_id)
    assert fake_hub.maint.ncp_flashed == files["app"][1]
    assert [c.get("part", "app") for c in fake_hub.calls("ncp/update/begin")] == [
        "app",
        "bootloader",
        "partition_table",
        "otadata",
    ]
    assert fake_hub.maint.ncp_parts == {r: d for r, (_n, d) in files.items() if r != "app"}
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


# Release signatures, with throwaway keys made here (never a release key).


def _raw(priv: Ed25519PrivateKey) -> bytes:
    return priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def _sign(priv: Ed25519PrivateKey, data: bytes) -> dict[str, str]:
    return {
        "alg": "ed25519",
        "key_id": firmware.key_id(_raw(priv)),
        "signature": base64.b64encode(priv.sign(data)).decode(),
    }


def _statement(repo: str, tag: str, board: str, role: str, name: str, data: bytes) -> str:
    return (
        f"zigbee-rs-release-image 1\nrepository {repo}\ntag {tag}\nboard {board}\nrole {role}\n"
        f"name {name}\nsize {len(data)}\nsha256 {hashlib.sha256(data).hexdigest()}\n"
    )


@pytest.fixture
def release_keys(monkeypatch: pytest.MonkeyPatch) -> tuple[Ed25519PrivateKey, Ed25519PrivateKey]:
    """This integration's anchors: a current and a next key."""
    current, nxt = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    monkeypatch.setattr(firmware, "RELEASE_KEYS", (_raw(current).hex(), _raw(nxt).hex()))
    return current, nxt


def publish_signed_hub(
    github: FakeGithub,
    key: Ed25519PrivateKey,
    version: str = "0.4.2",
    tamper: bool = False,
    published_as: str | None = None,
    statement_tag: str | None = None,
    files: dict[str, bytes] | None = None,
    repository: str = HUB_REPO,
) -> str:
    """A signed hub release (manifest signature and the Dongle Max app's statement); its statement.

    `published_as`: the GitHub release's tag, when not the manifest's (an old signed manifest
    republished under a newer tag); `statement_tag`: the tag the statement names; `files`: more
    assets (an `SHA256SUMS` of its own); `repository`: the repository the manifest names.
    """
    tag = f"hub-v{version}"
    manifest = hub_manifest(version, APP) | {"repository": repository}
    raw = json.dumps(manifest).encode()
    name = f"zrh-donglem-{version}-app.bin"
    text = _statement(HUB_REPO, statement_tag or tag, "sonoff-dongle-max", "app", name, APP)
    images = {
        "format": 1,
        "repository": HUB_REPO,
        "tag": tag,
        "images": [
            {
                "board": "sonoff-dongle-max",
                "role": "app",
                "name": name,
                "statement": text,
                "signature": _sign(key, text.encode()),
            }
        ],
    }
    github.add(
        HUB_REPO,
        published_as or tag,
        {
            "release-manifest.json": raw,
            "release-manifest.json.sig": json.dumps(
                _sign(key, raw + (b" " if tamper else b""))
            ).encode(),
            "image-signatures.json": json.dumps(images).encode(),
            name: APP,
            **(files or {}),
        },
    )
    return text


async def test_a_signed_hub_release_is_offered_and_its_statement_goes_to_the_hub(
    hass: HomeAssistant,
    fake_hub: FakeHub,
    config_entry: MockConfigEntry,
    github: FakeGithub,
    release_keys: tuple[Ed25519PrivateKey, Ed25519PrivateKey],
) -> None:
    current, _ = release_keys
    fake_hub.maint.dongle("0.4.1")
    text = publish_signed_hub(github, current)
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    st = await _check(hass, entity_id)
    assert (st.state, st.attributes["latest_version"]) == (STATE_ON, "0.4.2")
    assert (
        f"signed, release key {firmware.key_id(_raw(current))}" in st.attributes["release_summary"]
    )
    await _install(hass, entity_id)
    assert fake_hub.maint.fw_written == APP
    release = fake_hub.calls("firmware/begin")[0]["release"]
    assert release["statement"] == text
    assert release["signature"]["key_id"] == firmware.key_id(_raw(current))
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_a_signed_manifest_under_another_tag_or_an_older_release_is_not_offered(
    hass: HomeAssistant,
    fake_hub: FakeHub,
    config_entry: MockConfigEntry,
    github: FakeGithub,
    release_keys: tuple[Ed25519PrivateKey, Ed25519PrivateKey],
) -> None:
    current, _ = release_keys
    fake_hub.maint.dongle("0.4.3")
    # 0.4.2's validly signed manifest and signature republished as hub-v0.9.9.
    publish_signed_hub(github, current, published_as="hub-v0.9.9")
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    st = await _check(hass, entity_id)
    assert (st.state, st.attributes["latest_version"]) == (STATE_OFF, "0.4.3")
    assert "the signed manifest is 'hub-v0.4.2'" in st.attributes["release_summary"]
    with pytest.raises(HomeAssistantError):
        await _install(hass, entity_id)
    # The real 0.4.2, signed and older than the installed 0.4.3: not offered either.
    github.releases[HUB_REPO].clear()
    publish_signed_hub(github, current)
    st = await _check(hass, entity_id)
    assert st.state == STATE_OFF
    assert "older than the installed 0.4.3" in st.attributes["release_summary"]
    assert not fake_hub.calls("firmware/begin")
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_a_signed_manifest_of_another_repository_is_not_offered(
    hass: HomeAssistant,
    fake_hub: FakeHub,
    config_entry: MockConfigEntry,
    github: FakeGithub,
    release_keys: tuple[Ed25519PrivateKey, Ed25519PrivateKey],
) -> None:
    current, _ = release_keys
    fake_hub.maint.dongle("0.4.1")
    # Validly signed, its own tag, but another repository's manifest (an NCP's under a hub tag).
    publish_signed_hub(github, current, repository=NCP_REPO)
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    st = await _check(hass, entity_id)
    assert (st.state, st.attributes["latest_version"]) == (STATE_OFF, "0.4.1")
    assert f"of '{NCP_REPO}', not hub-v0.4.2 of {HUB_REPO}" in st.attributes["release_summary"]
    with pytest.raises(HomeAssistantError):
        await _install(hass, entity_id)
    assert not fake_hub.calls("firmware/begin")
    await hass.config_entries.async_unload(config_entry.entry_id)


def test_versions_that_do_not_compare_are_not_older() -> None:
    assert firmware.older("0.4.2", "0.4.3") is True
    assert firmware.older("0.4.3", "0.4.3") is False
    # An NCP that reports no version, no installed version: offered (the entity logs why).
    assert firmware.older("0.1.8", "zigbee-rs NCP") is None
    assert firmware.older("0.1.8", None) is None


async def test_a_statement_of_another_release_is_not_passed_on(
    hass: HomeAssistant,
    fake_hub: FakeHub,
    config_entry: MockConfigEntry,
    github: FakeGithub,
    release_keys: tuple[Ed25519PrivateKey, Ed25519PrivateKey],
) -> None:
    current, _ = release_keys
    fake_hub.maint.dongle("0.4.1")
    publish_signed_hub(github, current, statement_tag="hub-v0.3.0")
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    assert (await _check(hass, entity_id)).state == STATE_ON
    with pytest.raises(HomeAssistantError, match="names another tag"):
        await _install(hass, entity_id)
    assert not fake_hub.calls("firmware/begin")
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_a_verified_release_is_checked_against_its_signed_manifest_only(
    hass: HomeAssistant,
    fake_hub: FakeHub,
    config_entry: MockConfigEntry,
    github: FakeGithub,
    release_keys: tuple[Ed25519PrivateKey, Ed25519PrivateKey],
) -> None:
    current, _ = release_keys
    fake_hub.maint.dongle("0.4.1")
    # An SHA256SUMS that lists nothing: the signed manifest's SHA-256 is the check.
    publish_signed_hub(github, current, files={"SHA256SUMS": b""})
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    assert (await _check(hass, entity_id)).state == STATE_ON
    await _install(hass, entity_id)
    assert fake_hub.maint.fw_written == APP
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_rotation_a_release_signed_with_the_next_key_is_offered(
    hass: HomeAssistant,
    fake_hub: FakeHub,
    config_entry: MockConfigEntry,
    github: FakeGithub,
    release_keys: tuple[Ed25519PrivateKey, Ed25519PrivateKey],
) -> None:
    _, nxt = release_keys
    fake_hub.maint.dongle("0.4.1")
    publish_signed_hub(github, nxt)
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    st = await _check(hass, entity_id)
    assert (st.state, st.attributes["latest_version"]) == (STATE_ON, "0.4.2")
    assert firmware.key_id(_raw(nxt)) in st.attributes["release_summary"]
    await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize(
    ("release", "why"),
    [
        ("unsigned", "is not signed"),
        # The keys this integration ships (release_keys.py): hub 0.6.0 and earlier are unsigned.
        ("unsigned, shipped keys", "is not signed"),
        ("stranger", "does not trust"),
        ("tampered", "does not verify"),
    ],
)
async def test_an_unsigned_or_wrongly_signed_release_is_not_offered(
    hass: HomeAssistant,
    fake_hub: FakeHub,
    config_entry: MockConfigEntry,
    github: FakeGithub,
    release_keys: tuple[Ed25519PrivateKey, Ed25519PrivateKey],
    monkeypatch: pytest.MonkeyPatch,
    release: str,
    why: str,
) -> None:
    current, _ = release_keys
    fake_hub.maint.dongle("0.4.1")
    if release == "unsigned, shipped keys":
        monkeypatch.setattr(firmware, "RELEASE_KEYS", release_keys_module.RELEASE_KEYS)
        for raw in firmware.trusted_keys():
            Ed25519PublicKey.from_public_bytes(raw)
    if release.startswith("unsigned"):
        publish_hub(github, "0.4.2")
    else:
        stranger = Ed25519PrivateKey.generate()
        publish_signed_hub(
            github, stranger if release == "stranger" else current, tamper=release == "tampered"
        )
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    st = await _check(hass, entity_id)
    assert (st.state, st.attributes["latest_version"]) == (STATE_OFF, "0.4.1")
    assert why in st.attributes["release_summary"]
    with pytest.raises(HomeAssistantError):
        await _install(hass, entity_id)
    assert not fake_hub.calls("firmware/begin")
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_without_keys_a_release_is_offered_unchecked(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, github: FakeGithub
) -> None:
    fake_hub.maint.dongle("0.4.1")
    publish_hub(github, "0.4.2")
    await _setup(hass, config_entry)
    st = await _check(hass, _entity(hass, config_entry, "hub_firmware"))
    assert st.state == STATE_ON
    assert "signature not checked" in st.attributes["release_summary"]
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_a_signed_h2_release_sends_its_statement_with_the_upload(
    hass: HomeAssistant,
    fake_hub: FakeHub,
    config_entry: MockConfigEntry,
    github: FakeGithub,
    release_keys: tuple[Ed25519PrivateKey, Ed25519PrivateKey],
) -> None:
    current, _ = release_keys
    fake_hub.maint.s3_safeboot("0.5.0")
    fake_hub.maint.ncp_fw = "0.1.8"
    fake_hub.network["ncp"]["fw"] = "0.1.7"
    h2_app = b"\xe9" + bytes(range(100)) * 40
    name = "zrhp-ncp-h2-br-0.1.8-app.bin"
    app = {"name": name, "size": len(h2_app), "sha256": hashlib.sha256(h2_app).hexdigest()}
    manifest = {
        "schema": 1,
        "repository": NCP_REPO,
        "tag": "ncp-v0.1.8",
        "version": "0.1.8",
        "boards": [{"id": "thread-br-h2-ncp", "app_version": "0.1.8", "files": {"app": app}}],
        "gecko_images": [],
    }
    raw = json.dumps(manifest).encode()
    text = _statement(NCP_REPO, "ncp-v0.1.8", "thread-br-h2-ncp", "app", name, h2_app)
    # A statement of another board's file is never sent for this one.
    other = _statement(NCP_REPO, "ncp-v0.1.8", "esp32h2-devkit-ncp", "app", name, h2_app)
    images = {
        "format": 1,
        "images": [
            {
                "board": "esp32h2-devkit-ncp",
                "role": "app",
                "name": name,
                "statement": other,
                "signature": _sign(current, other.encode()),
            },
            {
                "board": "thread-br-h2-ncp",
                "role": "app",
                "name": name,
                "statement": text,
                "signature": _sign(current, text.encode()),
            },
        ],
    }
    github.add(
        NCP_REPO,
        "ncp-v0.1.8",
        {
            "release-manifest.json": raw,
            "release-manifest.json.sig": json.dumps(_sign(current, raw)).encode(),
            "image-signatures.json": json.dumps(images).encode(),
            name: h2_app,
        },
    )
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "ncp_firmware")
    st = await _check(hass, entity_id)
    assert (st.state, st.attributes["latest_version"]) == (STATE_ON, "0.1.8")
    assert "signed" in st.attributes["release_summary"]
    await _install(hass, entity_id)
    assert fake_hub.maint.ncp_flashed == h2_app
    assert fake_hub.calls("ncp/update/begin")[0]["release"]["statement"] == text
    await wait_for(hass, lambda: hass.states.get(entity_id).state == STATE_OFF)
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_a_pr2_hub_takes_its_own_h2_image_and_statement(
    hass: HomeAssistant,
    fake_hub: FakeHub,
    config_entry: MockConfigEntry,
    github: FakeGithub,
    release_keys: tuple[Ed25519PrivateKey, Ed25519PrivateKey],
) -> None:
    # Hub 0.7.0 on a ZBBridge-PR2 names its H2's release board; the Thread BR
    # board's image in the same release is not this radio's.
    current, _ = release_keys
    fake_hub.maint.s3_safeboot("0.7.0", board="sonoff-zbbridge-pr2")
    fake_hub.maint.ncp_release_board = "sonoff-zbbridge-pr2-h2-ncp"
    fake_hub.maint.ncp_fw = "0.1.9"
    fake_hub.network["ncp"]["fw"] = "0.1.8"
    br_app = b"\xe9" + bytes(range(100)) * 40
    pr2_app = b"\xe9" + bytes(range(99, -1, -1)) * 40
    files = {}
    boards = []
    images = []
    for board_id, name, data in (
        ("thread-br-h2-ncp", "zrhp-ncp-h2-br-0.1.9-app.bin", br_app),
        ("sonoff-zbbridge-pr2-h2-ncp", "zrhp-ncp-h2-pr2-0.1.9-app.bin", pr2_app),
    ):
        app = {"name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        boards.append({"id": board_id, "app_version": "0.1.9", "files": {"app": app}})
        text = _statement(NCP_REPO, "ncp-v0.1.9", board_id, "app", name, data)
        images.append(
            {
                "board": board_id,
                "role": "app",
                "name": name,
                "statement": text,
                "signature": _sign(current, text.encode()),
            }
        )
        files[name] = data
    manifest = {
        "schema": 1,
        "repository": NCP_REPO,
        "tag": "ncp-v0.1.9",
        "version": "0.1.9",
        "boards": boards,
        "gecko_images": [],
    }
    raw = json.dumps(manifest).encode()
    github.add(
        NCP_REPO,
        "ncp-v0.1.9",
        {
            "release-manifest.json": raw,
            "release-manifest.json.sig": json.dumps(_sign(current, raw)).encode(),
            "image-signatures.json": json.dumps({"format": 1, "images": images}).encode(),
            **files,
        },
    )
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "ncp_firmware")
    st = await _check(hass, entity_id)
    assert (st.state, st.attributes["latest_version"]) == (STATE_ON, "0.1.9")
    assert "zrhp-ncp-h2-pr2-0.1.9-app.bin" in st.attributes["release_summary"]
    await _install(hass, entity_id)
    assert fake_hub.maint.ncp_flashed == pr2_app
    statement = fake_hub.calls("ncp/update/begin")[0]["release"]["statement"]
    assert "board sonoff-zbbridge-pr2-h2-ncp\n" in statement
    await wait_for(hass, lambda: hass.states.get(entity_id).state == STATE_OFF)
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_a_local_ncp_upload_stays_possible_without_a_statement(
    hass: HomeAssistant,
    fake_hub: FakeHub,
    config_entry: MockConfigEntry,
    github: FakeGithub,
    tmp_path: Path,
    release_keys: tuple[Ed25519PrivateKey, Ed25519PrivateKey],
) -> None:
    # The offline path: a file by hand, with keys in the integration; the hub labels it.
    fake_hub.maint.dongle()
    image = tmp_path / "local.gbl"
    image.write_bytes(GBL)
    await _setup(hass, config_entry)
    hass.config.allowlist_external_dirs = {str(tmp_path)}
    res = await _ncp_update(hass, path=str(image), upload_only=True)
    assert res["image"]["kind"] == "zrhp"
    assert "release" not in fake_hub.calls("ncp/update/begin")[0]
    await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize(
    ("board", "chip", "offset", "suffix"),
    [
        ("thread-br-s3-hub-8mb-opi", "esp32s3", "0x20000", "8mb"),
        ("hmg01-plus-znp", "esp32", "0x10000", "lite"),
        ("zbbridge-pro", "esp32", "0x10000", "zbbp"),
        ("avatto-gw90", "esp32", "0x10000", "gw90"),
        ("eachen-zb-gw03", "esp32", "0x10000", "gw03"),
        ("sonoff-zbbridge-pr2", "esp32s3", "0x10000", "pr2"),
    ],
)
def test_the_repair_names_each_boards_updater_file_and_offset(
    board: str, chip: str, offset: str, suffix: str
) -> None:
    assert firmware.updater_reflash(board) == {
        "chip": chip,
        "offset": offset,
        "file": f"zrh-safeboot-VERSION-{suffix}.bin",
    }


async def test_a_keyless_updater_raises_a_repair_issue(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, github: FakeGithub
) -> None:
    # 0.5.x: no `trust` in firmware/status, the 0.1.0 updater has no key.
    fake_hub.maint.s3_safeboot("0.5.0")
    publish_hub(github, "0.5.0")
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    await _check(hass, entity_id)
    issue_id = f"updater_keyless_{config_entry.entry_id}"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_key == "updater_keyless"
    assert issue.translation_placeholders["updater"] == "zrh-safeboot-0.1.0"
    # The board's own updater file and offset (4 MB S3).
    assert {k: issue.translation_placeholders[k] for k in ("chip", "offset", "file")} == {
        "chip": "esp32s3",
        "offset": "0x10000",
        "file": "zrh-safeboot-VERSION-4mb.bin",
    }
    assert "release-signing.md" in issue.learn_more_url
    # A rotation it predates.
    fake_hub.maint.firmware["trust"] = {
        "updater": "other_keys",
        "updater_keys": ["aa"],
        "release_keys": ["bb"],
    }
    await _check(hass, entity_id)
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, issue_id).translation_key == "updater_other_keys"
    )
    # Reflashed: a keyed updater.
    fake_hub.maint.firmware["trust"] = {
        "updater": "keyed",
        "updater_keys": ["bb"],
        "release_keys": ["bb"],
    }
    await _check(hass, entity_id)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_the_updater_repairs_follow_the_hub_while_github_is_down(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, github: FakeGithub
) -> None:
    # An old keyless repair, then GitHub unreachable: the hub's own state still decides.
    fake_hub.maint.s3_safeboot("0.5.0")
    publish_hub(github, "0.5.0")
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    await _check(hass, entity_id)
    keyless = f"updater_keyless_{config_entry.entry_id}"
    broken = f"updater_broken_{config_entry.entry_id}"
    reg = ir.async_get(hass)
    assert reg.async_get_issue(DOMAIN, keyless) is not None
    github.down = True
    # The hub's updater install was cut short.
    fake_hub.maint.firmware["trust"] = {
        "updater": "unknown",
        "updater_keys": [],
        "release_keys": ["bb"],
    }
    fake_hub.maint.firmware["updater"] = {"state": "broken", "message": "did not finish"}
    await _check(hass, entity_id)
    assert reg.async_get_issue(DOMAIN, broken) is not None
    assert reg.async_get_issue(DOMAIN, keyless) is None
    # Installed again: no issue left, GitHub still down.
    fake_hub.maint.firmware["trust"] = {
        "updater": "keyed",
        "updater_keys": ["bb"],
        "release_keys": ["bb"],
    }
    fake_hub.maint.firmware["updater"] = {"state": "ok", "message": None}
    await _check(hass, entity_id)
    assert reg.async_get_issue(DOMAIN, broken) is None
    assert reg.async_get_issue(DOMAIN, keyless) is None
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_an_updater_being_installed_or_broken_is_no_keyless_repair(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, github: FakeGithub
) -> None:
    # A hub after 0.7.1 (API 1.13) installs its updater itself: while `factory` is written,
    # its trust marker reads as nothing (`unknown`), which is no keyless updater.
    fake_hub.maint.s3_safeboot("0.7.2")
    publish_hub(github, "0.7.2")
    fake_hub.maint.firmware["trust"] = {
        "updater": "unknown",
        "updater_keys": [],
        "release_keys": ["bb"],
    }
    fake_hub.maint.firmware["updater"] = {"state": "installing", "message": None}
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    await _check(hass, entity_id)
    keyless = f"updater_keyless_{config_entry.entry_id}"
    broken = f"updater_broken_{config_entry.entry_id}"
    reg = ir.async_get(hass)
    assert reg.async_get_issue(DOMAIN, keyless) is None
    assert reg.async_get_issue(DOMAIN, broken) is None
    # Cut short: its own repair, pointing at the hub's Settings > Firmware.
    fake_hub.maint.firmware["updater"] = {
        "state": "broken",
        "message": "the install of updater zrh-safeboot-0.2.2 did not finish",
    }
    await _check(hass, entity_id)
    issue = reg.async_get_issue(DOMAIN, broken)
    assert issue is not None and issue.translation_key == "updater_broken"
    assert "did not finish" in issue.translation_placeholders["message"]
    assert "safeboot.md" in issue.learn_more_url
    assert reg.async_get_issue(DOMAIN, keyless) is None
    # Installed again: keyed, no issue left.
    fake_hub.maint.firmware["updater"] = {
        "state": "ok",
        "message": "updater zrh-safeboot-0.2.2 installed",
    }
    fake_hub.maint.firmware["trust"] = {
        "updater": "keyed",
        "updater_keys": ["bb"],
        "release_keys": ["bb"],
    }
    await _check(hass, entity_id)
    assert reg.async_get_issue(DOMAIN, broken) is None
    assert reg.async_get_issue(DOMAIN, keyless) is None
    await hass.config_entries.async_unload(config_entry.entry_id)


# The hub images of the published releases, as the hub firmware describes itself (zigbee-rs-hub
# at hub-v0.6.0 and hub-v0.7.0): `firmware/status` `board` is the manifest's id of every
# released image (firmware/hub `resources::board_id`, firmware/gateway `safeboot::board` and
# `update::board`), `method` `safeboot` on the updater layouts and none on the Dongle Max's A/B
# slots; the image family from `version` (`zrh-gw90-0.6.0`), hub/info `edition`, hub/system
# `build.psram`.
HUB_IMAGES: dict[str, tuple[str | None, str, str, str]] = {
    "thread-br-s3-hub-8mb": ("safeboot", "tbr-hub", "standard", "quad"),
    "thread-br-s3-hub-8mb-opi": ("safeboot", "tbr-hub", "standard", "octal"),
    "thread-br-s3-hub-4mb": ("safeboot", "tbr-hub", "standard", "quad"),
    "thread-br-s3-hub-4mb-opi": ("safeboot", "tbr-hub", "standard", "octal"),
    "thread-br-s3-hub-8mb-devtools": ("safeboot", "tbr-hub", "devtools", "quad"),
    "thread-br-s3-hub-8mb-devtools-opi": ("safeboot", "tbr-hub", "devtools", "octal"),
    "sonoff-dongle-max": (None, "zrh-donglem", "standard", "quad"),
    "sonoff-dongle-max-devtools": (None, "zrh-donglem", "devtools", "quad"),
    "hmg01-plus": ("safeboot", "zrh-lite", "standard", "none"),
    "hmg01-plus-znp": ("safeboot", "zrh-lite-znp", "standard", "none"),
    "zbbridge-pro": ("safeboot", "zrh-zbbp", "standard", "quad"),
    "avatto-gw90": ("safeboot", "zrh-gw90", "standard", "none"),
    "eachen-zb-gw03": ("safeboot", "zrh-gw03", "standard", "none"),
    "sonoff-zbbridge-pr2": ("safeboot", "zrh-pr2", "standard", "octal"),
    "sonoff-zbbridge-pr2-matter": ("safeboot", "zrh-pr2-matter", "standard", "octal"),
}
FIXTURES = Path(__file__).parent / "fixtures"
HUB_MANIFESTS = [
    FIXTURES / "hub-v0.6.0-release-manifest.json",
    FIXTURES / "hub-v0.7.0-release-manifest.json",
]


def lean_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    """The signed manifest as hub 0.7.1 slims it (zigbee-rs-hub tools/release-images.py
    `lean_manifest`: the rest moves to `release-manifest-full.json`)."""
    top = ("schema", "product", "name", "repository", "tag", "version", "prerelease")
    board_keys = ("id", "product", "firmware", "edition", "chip_family", "chip", "flash_size")
    board_keys += ("psram", "features", "app_version", "safeboot_version", "layout")
    lean = {k: manifest[k] for k in top if k in manifest}
    lean["boards"] = [
        {k: b[k] for k in board_keys if k in b}
        | {
            "files": {
                "app": {k: b["files"]["app"][k] for k in ("name", "size", "sha256", "offset")}
            }
        }
        for b in manifest["boards"]
    ]
    return lean


@pytest.mark.parametrize("lean", [False, True], ids=["published", "lean"])
@pytest.mark.parametrize("path", HUB_MANIFESTS, ids=lambda p: p.name.split("-release")[0])
def test_every_released_hub_finds_its_image(path: Path, lean: bool) -> None:
    manifest = json.loads(path.read_text())
    if lean:
        manifest = lean_manifest(manifest)
    assert {b["id"] for b in manifest["boards"]} <= set(HUB_IMAGES)
    for b in manifest["boards"]:
        _method, family, edition, psram = HUB_IMAGES[b["id"]]
        devtools = edition == "devtools"
        picked = firmware.pick_hub_board(manifest, family, devtools, psram, b["id"])
        assert picked is not None, b["id"]
        assert picked["id"] == b["id"]
        assert picked["files"]["app"]["name"].startswith(f"{family}-{manifest['version']}-")
        # A build that names no board (the GW90-TI's and ZB-GW03's before their release):
        # the family, the edition and the PSRAM variant; the S3 images always name theirs.
        if family != "tbr-hub":
            assert firmware.pick_hub_board(manifest, family, devtools, psram)["id"] == b["id"]


def test_the_published_hub_v070_manifest_verifies_with_the_shipped_keys() -> None:
    data = HUB_MANIFESTS[1].read_bytes()
    sig = json.loads((FIXTURES / "hub-v0.7.0-release-manifest.json.sig").read_text())
    keys = [bytes.fromhex(k) for k in release_keys_module.RELEASE_KEYS]
    assert firmware.verify_detached(data, sig, keys, "hub-v0.7.0") == "9f5af66f6b888699"


def publish_real_hub(github: FakeGithub, path: Path, **extra: Any) -> dict[str, Any]:
    """A release with a published manifest (its images not downloadable)."""
    manifest = json.loads(path.read_text())
    return github.add(
        HUB_REPO,
        manifest["tag"],
        {"release-manifest.json": json.dumps(manifest).encode()},
        **extra,
    )


def gateway_safeboot(fake_hub: FakeHub, board: str | None, image: str, version: str) -> None:
    """The fake as a lite gateway on its safeboot table running `image`-`version`."""
    fake_hub.maint.lite_safeboot(version)
    fake_hub.maint.system["version"] = f"{image}-{version}"
    fake_hub.maint.firmware |= {"board": board, "version": f"{image}-{version}"}


async def test_a_large_release_list_is_read(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, github: FakeGithub
) -> None:
    # Hub 0.7.0 took GitHub's list of releases (their assets in full) past 1 MiB: the
    # check failed for every hub. The newest release here alone lists 2 MB.
    gateway_safeboot(fake_hub, "avatto-gw90", "zrh-gw90", "0.6.0")
    publish_real_hub(github, HUB_MANIFESTS[0])
    publish_real_hub(github, HUB_MANIFESTS[1], body="x" * (2 * 1024 * 1024))
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    st = await _check(hass, entity_id)
    assert (st.state, st.attributes["latest_version"]) == (STATE_ON, "0.7.0")
    assert "zrh-gw90-0.7.0-app.bin" in st.attributes["release_summary"]
    assert {k: st.attributes[k] for k in ("update_check", "board", "release_board")} == {
        "update_check": "ok",
        "board": "avatto-gw90",
        "release_board": "avatto-gw90",
    }
    assert st.attributes["install_method"] == "safeboot"
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_a_board_the_release_lacks_raises_a_repair_issue(
    hass: HomeAssistant,
    fake_hub: FakeHub,
    config_entry: MockConfigEntry,
    github: FakeGithub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # hub-v0.6.0 has no image of the ZB-GW03: nothing is offered, and the issue and the
    # entity's attributes say why.
    gateway_safeboot(fake_hub, "eachen-zb-gw03", "zrh-gw03", "0.5.9")
    publish_real_hub(github, HUB_MANIFESTS[0])
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    assert hass.states.get(entity_id).attributes["update_check"] is None
    st = await _check(hass, entity_id)
    assert (st.state, st.attributes["latest_version"]) == (STATE_OFF, "0.5.9")
    assert st.attributes["release_board"] is None
    assert "hub-v0.6.0 has no single image" in st.attributes["update_check"]
    assert "eachen-zb-gw03" in st.attributes["update_check"]
    issue_id = f"hub_board_unknown_{config_entry.entry_id}"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_key == "hub_board_unknown"
    assert {k: issue.translation_placeholders[k] for k in ("board", "image", "tag")} == {
        "board": "eachen-zb-gw03",
        "image": "zrh-gw03",
        "tag": "hub-v0.6.0",
    }
    assert "zbbridge-pro" in issue.translation_placeholders["boards"]
    # A check that fails, or finds no release, leaves no issue behind (a later check
    # raises it again with the release it found).
    monkeypatch.setattr(firmware, "GITHUB_API", "http://127.0.0.1:1")
    st = await _check(hass, entity_id)
    assert st.attributes["update_check"].startswith("Update check failed")
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    monkeypatch.setattr(firmware, "GITHUB_API", github.base_url)
    await _check(hass, entity_id)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    published = github.releases.pop(HUB_REPO)
    st = await _check(hass, entity_id)
    assert st.attributes["update_check"] == f"No hub-v* release of {HUB_REPO}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    github.releases[HUB_REPO] = published
    # The next release has it: offered, the issue gone.
    publish_real_hub(github, HUB_MANIFESTS[1])
    st = await _check(hass, entity_id)
    assert (st.state, st.attributes["latest_version"]) == (STATE_ON, "0.7.0")
    assert st.attributes["release_board"] == "eachen-zb-gw03"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_a_hub_listing_no_maintenance_yet_gets_its_firmware_entity(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, github: FakeGithub
) -> None:
    # Hub 0.6.0 lists `maintenance` only once its NCP session is up, and answers neither
    # hub/system's firmware here; its `firmware/*` answers from the start.
    gateway_safeboot(fake_hub, "zbbridge-pro", "zrh-zbbp", "0.6.0")
    fake_hub.maint.system["build"]["psram"] = "quad"
    fake_hub.maint.maintenance = None
    fake_hub.maint.firmware_unlisted = True
    publish_real_hub(github, HUB_MANIFESTS[1])
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    assert entity_id is not None
    assert _entity(hass, config_entry, "ncp_firmware") is None
    st = await _check(hass, entity_id)
    assert (st.state, st.attributes["latest_version"]) == (STATE_ON, "0.7.0")
    assert st.attributes["release_board"] == "zbbridge-pro"
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_maintenance_announced_later_adds_the_firmware_entities(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, github: FakeGithub
) -> None:
    # A hub without `maintenance` nor `firmware/*` at the connection; its NCP session comes
    # up and `hub_updated` (topic `network`) lists the features.
    await _setup(hass, config_entry)
    assert _entity(hass, config_entry, "hub_firmware") is None
    fake_hub.maint.dongle("0.6.0")
    await fake_hub.push(
        "network", {"topic": "hub_updated", "maintenance": fake_hub.maint.maintenance}
    )
    await wait_for(hass, lambda: _entity(hass, config_entry, "ncp_firmware") is not None)
    assert _entity(hass, config_entry, "hub_firmware") is not None
    assert config_entry.runtime_data.info["maintenance"] == fake_hub.maint.maintenance
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_an_older_release_without_the_hubs_board_raises_no_issue(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, github: FakeGithub
) -> None:
    # A ZB-GW03 already on 0.7.0: hub-v0.6.0 (without its image) is older, not missing.
    gateway_safeboot(fake_hub, "eachen-zb-gw03", "zrh-gw03", "0.7.0")
    publish_real_hub(github, HUB_MANIFESTS[0])
    await _setup(hass, config_entry)
    st = await _check(hass, _entity(hass, config_entry, "hub_firmware"))
    assert st.state == STATE_OFF
    assert "older than the installed 0.7.0" in st.attributes["update_check"]
    issue_id = f"hub_board_unknown_{config_entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_pre_releases_filling_the_page_fall_back_to_the_latest_release(
    hass: HomeAssistant, fake_hub: FakeHub, config_entry: MockConfigEntry, github: FakeGithub
) -> None:
    gateway_safeboot(fake_hub, "avatto-gw90", "zrh-gw90", "0.6.0")
    publish_real_hub(github, HUB_MANIFESTS[1])
    for n in range(firmware.RELEASES_PER_PAGE):
        github.add(HUB_REPO, f"hub-v0.8.0-rc.{n}", {}, prerelease=True)
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    st = await _check(hass, entity_id)
    assert (st.state, st.attributes["latest_version"]) == (STATE_ON, "0.7.0")
    assert f"latest {HUB_REPO}" in github.requests
    # GitHub's latest release of another product: none of the hub's.
    github.add(HUB_REPO, "definitions-v9.0", {})
    st = await _check(hass, entity_id)
    assert st.state == STATE_OFF
    assert st.attributes["update_check"] == f"No hub-v* release of {HUB_REPO}"
    await hass.config_entries.async_unload(config_entry.entry_id)


LINUX_BIN = b"\x7fELF" + bytes(range(256)) * 40


async def test_a_linux_hub_downloads_its_own_release(
    hass: HomeAssistant,
    fake_hub: FakeHub,
    config_entry: MockConfigEntry,
    github: FakeGithub,
) -> None:
    """The Linux hub with its own download: asked for the release by its tag, followed until it is back."""
    fake_hub.maint.linux("0.7.1")
    github.add(
        HUB_REPO,
        "hub-v0.7.2",
        {
            "release-manifest.json": json.dumps(hub_manifest("0.7.2", APP)).encode(),
            "zigbee-rs-hub-0.7.2-linux-x86_64": LINUX_BIN,
        },
    )
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    st = await _check(hass, entity_id)
    assert (st.state, st.attributes["latest_version"]) == (STATE_ON, "0.7.2")
    assert "zigbee-rs-hub-0.7.2-linux-x86_64" in st.attributes["release_summary"]
    assert st.attributes["install_method"] == "linux"
    # Not a board of the manifest: no repair issue for it.
    assert (
        ir.async_get(hass).async_get_issue(
            DOMAIN, firmware.board_issue_id(config_entry.runtime_data)
        )
        is None
    )
    await _install(hass, entity_id)
    assert [c["tag"] for c in fake_hub.calls("firmware/update")] == ["hub-v0.7.2"]
    assert not fake_hub.calls("firmware/begin")
    st = hass.states.get(entity_id)
    assert (st.state, st.attributes["installed_version"]) == (STATE_OFF, "0.7.2")
    assert "get hub-v0.7.2/zigbee-rs-hub-0.7.2-linux-x86_64" not in github.requests
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_a_linux_hub_without_https_gets_the_binary_uploaded_with_its_statement(
    hass: HomeAssistant,
    fake_hub: FakeHub,
    config_entry: MockConfigEntry,
    github: FakeGithub,
    release_keys: tuple[Ed25519PrivateKey, Ed25519PrivateKey],
) -> None:
    """A MIPS build downloads nothing: Home Assistant uploads the release's binary and its statement."""
    current, _ = release_keys
    fake_hub.maint.linux("0.7.1", online=False, arch="mipsel")
    fake_hub.maint.fw_image_version = "0.7.2"
    name = "zigbee-rs-hub-0.7.2-linux-mipsel"
    raw = json.dumps(hub_manifest("0.7.2", APP) | {"repository": HUB_REPO}).encode()
    text = _statement(HUB_REPO, "hub-v0.7.2", "-", "extra", name, LINUX_BIN)
    images = {
        "format": 1,
        "images": [
            {
                "board": "-",
                "role": "extra",
                "name": name,
                "statement": text,
                "signature": _sign(current, text.encode()),
            }
        ],
    }
    github.add(
        HUB_REPO,
        "hub-v0.7.2",
        {
            "release-manifest.json": raw,
            "release-manifest.json.sig": json.dumps(_sign(current, raw)).encode(),
            "image-signatures.json": json.dumps(images).encode(),
            name: LINUX_BIN,
        },
    )
    await _setup(hass, config_entry)
    entity_id = _entity(hass, config_entry, "hub_firmware")
    st = await _check(hass, entity_id)
    assert (st.state, st.attributes["latest_version"]) == (STATE_ON, "0.7.2")
    await _install(hass, entity_id)
    assert fake_hub.maint.fw_written == LINUX_BIN
    begin = fake_hub.calls("firmware/begin")[0]
    assert begin["release"]["statement"] == text
    assert fake_hub.maint.reboots == 1
    assert hass.states.get(entity_id).attributes["installed_version"] == "0.7.2"
    await hass.config_entries.async_unload(config_entry.entry_id)
