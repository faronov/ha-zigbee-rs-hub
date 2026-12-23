"""Device pictures: the option, the image entities, the URL rule and offline installs."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
import logging

from aiohttp import web
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.zigbee_rs_hub import pictures
from custom_components.zigbee_rs_hub.const import CONF_DEVICE_PICTURES, DOMAIN
from custom_components.zigbee_rs_hub.pictures import DATA_PICTURES, picture_urls
from homeassistant.components.image import Image
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .fake_hub import LIGHT_DEV, REMOTE_DEV, SENSOR_DEV, FakeHub
from .test_init import wait_for

# Larger than a chunk of the response: read whole.
PNG = b"\x89PNG\r\n\x1a\n" + b"picture of a plug" * 20_000
OTHER_PNG = b"\x89PNG\r\n\x1a\n" + b"picture of a remote"
LOGGERS = (
    "custom_components.zigbee_rs_hub.pictures",
    "custom_components.zigbee_rs_hub.image",
    "homeassistant.components.image",
)


class PictureServer:
    """Zigbee2MQTT's device images on 127.0.0.1; `fail`: answers 503."""

    def __init__(self, files: dict[str, bytes]) -> None:
        """Serves `files` under /images/devices/."""
        self.files = files
        self.requests: list[str] = []
        self.fail = False
        self.port = 0
        self._runner: web.AppRunner | None = None

    @property
    def base(self) -> str:
        """The image folder's URL."""
        return f"http://127.0.0.1:{self.port}/images/devices/"

    async def start(self) -> None:
        """Listen."""
        app = web.Application()
        app.router.add_get("/images/devices/{name}", self._handler)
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

    async def _handler(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        self.requests.append(name)
        if self.fail:
            raise web.HTTPServiceUnavailable
        if name not in self.files:
            raise web.HTTPNotFound
        return web.Response(body=self.files[name], content_type="image/png")


async def shown(hass: HomeAssistant, entity_id: str) -> Image:
    """The picture an image entity serves."""
    entity = hass.data["image"].get_entity(entity_id)
    return Image(content_type=entity.content_type, content=await entity.async_image())


@pytest.fixture
async def picture_server(monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[PictureServer]:
    """The image folder, with a picture of TS011F_plug_1 only."""
    server = PictureServer({"TS011F_plug_1.png": PNG})
    await server.start()
    monkeypatch.setattr(pictures, "PICTURE_BASE", server.base)
    yield server
    await server.stop()


def resolve(fake_hub: FakeHub) -> None:
    """The sensor is a NEO white label of TS011F_plug_1; the light's model has no picture."""
    fake_hub.devices[SENSOR_DEV].update(model="NAS-WR01B", definition_model="TS011F_plug_1")
    fake_hub.devices[LIGHT_DEV].update(definition_model="Dimmer")
    fake_hub.devices[REMOTE_DEV].update(definition_model=None)


async def start(hass: HomeAssistant, entry: MockConfigEntry, enabled: bool = True) -> None:
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, options={CONF_DEVICE_PICTURES: enabled})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def picture_eid(hass: HomeAssistant, device_id: str) -> str | None:
    return er.async_get(hass).async_get_entity_id("image", DOMAIN, f"{device_id}_picture")


def picture_entities(hass: HomeAssistant, entry: MockConfigEntry) -> list[str]:
    reg = er.async_get(hass)
    return [
        e.unique_id
        for e in er.async_entries_for_config_entry(reg, entry.entry_id)
        if e.domain == "image"
    ]


def test_picture_urls() -> None:
    """The hub web UI's rule, with its own test cases (crates/hub-web/src/lib.rs)."""
    base = "https://www.zigbee2mqtt.io/images/devices/"
    assert picture_urls({"model": "TS011F", "definition_model": None}) == []
    assert picture_urls({"model": "TS011F"}) == []
    assert picture_urls(
        {"manufacturer": "NEO", "model": "NAS-WR01B", "definition_model": "TS011F_plug_1"}
    ) == [f"{base}NAS-WR01B.png", f"{base}TS011F_plug_1.png"]
    assert picture_urls(
        {"manufacturer": "NEO", "model": "NAS-WR01B", "definition_model": "NAS-WR01B"}
    ) == [f"{base}NAS-WR01B.png"]
    assert (
        picture_urls({"model": "EIGHTREE Socket", "definition_model": "TS011F_plug_1"})[0]
        == f"{base}EIGHTREE-Socket.png"
    )
    # `/ : '` and space → `-`, then encodeURIComponent; no model: the definition's.
    assert picture_urls({"model": None, "definition_model": "a/b:c'd e(1)+ü*!~"}) == [
        f"{base}a-b-c-d-e(1)%2B%C3%BC*!~.png"
    ]


async def test_off_by_default(
    hass: HomeAssistant,
    fake_hub: FakeHub,
    picture_server: PictureServer,
    setup_entry: MockConfigEntry,
) -> None:
    resolve(fake_hub)
    assert CONF_DEVICE_PICTURES not in setup_entry.options
    assert picture_entities(hass, setup_entry) == []
    assert picture_server.requests == []


async def test_device_pictures(
    hass: HomeAssistant,
    fake_hub: FakeHub,
    picture_server: PictureServer,
    config_entry: MockConfigEntry,
) -> None:
    resolve(fake_hub)
    await start(hass, config_entry)
    # One per device; groups and the hub get none.
    assert sorted(picture_entities(hass, config_entry)) == sorted(
        f"{d}_picture" for d in (SENSOR_DEV, LIGHT_DEV, REMOTE_DEV)
    )
    sensor = picture_eid(hass, SENSOR_DEV)
    await wait_for(hass, lambda: hass.states.get(sensor).state != STATE_UNAVAILABLE)
    # The white label's picture first, then its definition's.
    assert picture_server.requests.index("NAS-WR01B.png") < picture_server.requests.index(
        "TS011F_plug_1.png"
    )
    image = await shown(hass, sensor)
    assert (image.content, image.content_type) == (PNG, "image/png")
    entry = er.async_get(hass).async_get(sensor)
    assert entry.entity_category is None
    assert entry.disabled_by is None
    # No picture of the model, no definition: unavailable; without a
    # definition nothing is asked.
    await wait_for(hass, lambda: "Dimmer.png" in picture_server.requests)
    await hass.async_block_till_done()
    assert hass.states.get(picture_eid(hass, LIGHT_DEV)).state == STATE_UNAVAILABLE
    remote = picture_eid(hass, REMOTE_DEV)
    assert hass.states.get(remote).state == STATE_UNAVAILABLE
    assert sorted(picture_server.requests) == ["Dimmer.png", "NAS-WR01B.png", "TS011F_plug_1.png"]

    # A definition resolved later brings the picture.
    picture_server.files["E1524.png"] = OTHER_PNG
    dev = {**fake_hub.devices[REMOTE_DEV], "model": "E1524", "definition_model": "E1524"}
    fake_hub.devices[REMOTE_DEV] = dev
    await fake_hub.push("devices", {"topic": "device_updated", "device": dev})
    await wait_for(hass, lambda: hass.states.get(remote).state != STATE_UNAVAILABLE)
    assert (await shown(hass, remote)).content == OTHER_PNG

    # Kept on disk: after a restart nothing is downloaded again.
    await hass.config_entries.async_unload(config_entry.entry_id)
    hass.data.pop(DATA_PICTURES)
    picture_server.requests.clear()
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    await wait_for(hass, lambda: hass.states.get(sensor).state != STATE_UNAVAILABLE)
    await wait_for(hass, lambda: hass.states.get(remote).state != STATE_UNAVAILABLE)
    assert picture_server.requests == []
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_option_adds_and_removes_the_entities(
    hass: HomeAssistant,
    fake_hub: FakeHub,
    picture_server: PictureServer,
    config_entry: MockConfigEntry,
) -> None:
    resolve(fake_hub)
    await start(hass, config_entry, enabled=False)
    assert picture_entities(hass, config_entry) == []

    async def set_option(value: bool) -> None:
        flow = await hass.config_entries.options.async_init(config_entry.entry_id)
        flow = await hass.config_entries.options.async_configure(
            flow["flow_id"], {"next_step_id": "device_pictures"}
        )
        assert flow["step_id"] == "device_pictures"
        await hass.config_entries.options.async_configure(
            flow["flow_id"], {CONF_DEVICE_PICTURES: value}
        )
        await hass.async_block_till_done()

    await set_option(True)
    assert len(picture_entities(hass, config_entry)) == 3
    sensor = picture_eid(hass, SENSOR_DEV)
    await wait_for(hass, lambda: hass.states.get(sensor).state != STATE_UNAVAILABLE)

    await set_option(False)
    assert picture_entities(hass, config_entry) == []
    assert hass.states.get(sensor) is None
    assert config_entry.options[CONF_DEVICE_PICTURES] is False
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_offline_install(
    hass: HomeAssistant,
    fake_hub: FakeHub,
    picture_server: PictureServer,
    config_entry: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The site does not answer: unavailable pictures, one log line, a later retry."""
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(pictures, "RETRY_MIN", 0.5)
    picture_server.fail = True
    resolve(fake_hub)
    await start(hass, config_entry)
    sensor = picture_eid(hass, SENSOR_DEV)
    await wait_for(hass, lambda: len(picture_server.requests) >= 1)
    await asyncio.sleep(0.2)
    await hass.async_block_till_done()
    assert hass.states.get(sensor).state == STATE_UNAVAILABLE
    # A failure is no missing picture: the definition's is not tried, and
    # nothing more is asked until the retry.
    assert set(picture_server.requests) <= {"NAS-WR01B.png", "Dimmer.png"}

    picture_server.fail = False
    await wait_for(hass, lambda: hass.states.get(sensor).state != STATE_UNAVAILABLE)
    assert (await shown(hass, sensor)).content == PNG
    ours = [r for r in caplog.records if r.name.startswith(LOGGERS)]
    assert not [r for r in ours if r.levelno >= logging.WARNING], ours
    logged = [
        r.getMessage() for r in ours if r.name == pictures.__name__ and r.levelno == logging.INFO
    ]
    assert len(logged) == 2, logged
    assert "cannot download" in logged[0]
    assert "answers again" in logged[1]
    await hass.config_entries.async_unload(config_entry.entry_id)
