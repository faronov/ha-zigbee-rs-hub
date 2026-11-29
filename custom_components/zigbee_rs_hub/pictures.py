"""Device pictures from Zigbee2MQTT's site, as the hub's web UI shows them.

The hub has no pictures of its own: its web UI loads Zigbee2MQTT's image of
the device's resolved definition in the browser (device-support 4.1,
`definition_model`). The option `device_pictures` (off by default: the one
outside resource, as in the web UI) gives every device an image entity
with that picture, fetched by Home Assistant and kept on disk.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
import hashlib
from http import HTTPStatus
import logging
import os
from pathlib import Path
import re
import time
from typing import Any
from urllib.parse import quote, urlsplit

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# The hub's web UI: `Z2MI` of crates/hub-web/web/index.html.
PICTURE_BASE = "https://www.zigbee2mqtt.io/images/devices/"
# Zigbee2MQTT's file names replace these by `-`.
_UNSAFE = re.compile(r"[/:' ]")
# What JavaScript's encodeURIComponent leaves alone besides `quote`'s own.
_URI_COMPONENT_SAFE = "!*'()"

PICTURE_TIMEOUT = aiohttp.ClientTimeout(total=10)
PICTURE_MAX_SIZE = 2 * 1024 * 1024
# Downloads at once, for a snapshot of many devices.
PICTURE_DOWNLOADS = 4
# Pictures are downloaded again after this, a missing one looked for again
# after that; until then the copy on disk (or its absence) is used.
PICTURE_MAX_AGE = 30 * 24 * 3600
PICTURE_MISSING_AGE = 7 * 24 * 3600
# After a failed download nothing is fetched for a while, doubling to the
# maximum while the site stays away.
RETRY_MIN = 60.0
RETRY_MAX = 3600.0

_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF8", "image/gif"),
)

DATA_PICTURES: HassKey[PictureStore] = HassKey(f"{DOMAIN}_pictures")


def picture_urls(device: Mapping[str, Any]) -> list[str]:
    """Zigbee2MQTT picture URLs of a hub device record, in the order to try.

    The hub's web UI rule (`picL` of crates/hub-web/web/index.html): only a
    device with a resolved definition (`definition_model`) has one; its
    `model` (a white label's) first, then `definition_model`; `/`, `:`, `'`
    and space become `-`, the rest is URI-component encoded.
    """
    if not device.get("definition_model"):
        return []
    urls: list[str] = []
    for model in (device.get("model"), device.get("definition_model")):
        if not isinstance(model, str) or not model:
            continue
        url = f"{PICTURE_BASE}{quote(_UNSAFE.sub('-', model), safe=_URI_COMPONENT_SAFE)}.png"
        if url not in urls:
            urls.append(url)
    return urls


def pictures_dir(hass: HomeAssistant) -> str:
    """Where downloaded pictures are kept: HA's cache directory (not backed up)."""
    cache_path = getattr(hass.config, "cache_path", None)
    if cache_path is not None:
        return cache_path(DOMAIN, "pictures")
    return hass.config.path(".cache", DOMAIN, "pictures")


def picture_store(hass: HomeAssistant) -> PictureStore:
    """The pictures of all hubs of this Home Assistant."""
    if (store := hass.data.get(DATA_PICTURES)) is None:
        store = hass.data[DATA_PICTURES] = PictureStore(hass)
    return store


@dataclass(frozen=True, slots=True)
class Picture:
    """A downloaded picture."""

    content: bytes
    content_type: str
    # When it was downloaded.
    updated: datetime


class Outcome(Enum):
    """A URL without a picture."""

    # The site has none (404, 410, no picture we take): the next URL is tried.
    MISSING = "missing"
    # Not reached, or it answered something else: tried again later.
    FAILED = "failed"


def _content_type(data: bytes) -> str | None:
    for magic, content_type in _MAGIC:
        if data.startswith(magic):
            return content_type
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _read(path: Path) -> tuple[bytes, float] | None:
    try:
        return path.read_bytes(), path.stat().st_mtime
    except OSError:
        return None


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


class PictureStore:
    """Downloads pictures once and keeps them in memory and on disk.

    A file per URL in `pictures_dir` (empty: the site has no such picture).
    A failed download is logged once (and once when the site is back) and
    stops all downloads for a while, so an installation without internet
    access gets unavailable picture entities, not a log full of errors.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        """Store of `hass`."""
        self.hass = hass
        self._dir = Path(pictures_dir(hass))
        self._memory: dict[str, Picture | None] = {}
        self._pending: dict[str, asyncio.Task[Picture | Outcome]] = {}
        self._downloads = asyncio.Semaphore(PICTURE_DOWNLOADS)
        self._retry_at = 0.0
        self._backoff = 0.0
        self._unreachable = False

    def retry_in(self) -> float:
        """Seconds until downloads are tried again after a failure."""
        return max(self._retry_at - time.monotonic(), 1.0)

    async def async_get(self, url: str) -> Picture | Outcome:
        """The picture at `url`, from memory, disk or the site."""
        if url in self._memory:
            return self._memory[url] or Outcome.MISSING
        task = self._pending.get(url)
        if task is None:
            task = self.hass.async_create_background_task(
                self._async_load(url), f"{DOMAIN} picture {url}"
            )
            self._pending[url] = task
            task.add_done_callback(lambda _t: self._pending.pop(url, None))
        # A caller that goes away does not cancel the others' download.
        return await asyncio.shield(task)

    def _path(self, url: str) -> Path:
        return self._dir / hashlib.sha256(url.encode()).hexdigest()[:32]

    async def _async_load(self, url: str) -> Picture | Outcome:
        path = self._path(url)
        cached = await self.hass.async_add_executor_job(_read, path)
        if cached is not None:
            data, mtime = cached
            age = time.time() - mtime
            if age < (PICTURE_MAX_AGE if data else PICTURE_MISSING_AGE):
                return self._remember(url, data, mtime)
        result = await self._async_download(url)
        if result is Outcome.FAILED:
            # An old copy is better than none.
            return self._remember(url, *cached) if cached is not None else result
        data = b"" if result is Outcome.MISSING else result
        try:
            await self.hass.async_add_executor_job(_write, path, data)
        except OSError as err:
            _LOGGER.debug("Cannot keep the picture %s in %s: %s", url, self._dir, err)
        return self._remember(url, data, time.time())

    def _remember(self, url: str, data: bytes, mtime: float) -> Picture | Outcome:
        content_type = _content_type(data)
        if content_type is None:
            self._memory[url] = None
            return Outcome.MISSING
        picture = Picture(data, content_type, dt_util.utc_from_timestamp(mtime))
        self._memory[url] = picture
        return picture

    async def _async_download(self, url: str) -> bytes | Outcome:
        async with self._downloads:
            if time.monotonic() < self._retry_at:
                return Outcome.FAILED
            session = async_get_clientsession(self.hass)
            try:
                async with session.get(url, timeout=PICTURE_TIMEOUT) as resp:
                    if resp.status in (HTTPStatus.NOT_FOUND, HTTPStatus.GONE):
                        self._reachable()
                        return Outcome.MISSING
                    if resp.status != HTTPStatus.OK:
                        return self._failed(url, f"HTTP {resp.status}")
                    data = bytearray()
                    async for chunk in resp.content.iter_chunked(64 * 1024):
                        data += chunk
                        if len(data) > PICTURE_MAX_SIZE:
                            break
            except (aiohttp.ClientError, TimeoutError) as err:
                return self._failed(url, str(err) or type(err).__name__)
        self._reachable()
        if len(data) > PICTURE_MAX_SIZE or _content_type(data) is None:
            # The site answers, but not with a picture we take: as none.
            _LOGGER.debug("Device picture %s: not a PNG, JPEG, GIF or WebP picture", url)
            return Outcome.MISSING
        return bytes(data)

    def _failed(self, url: str, reason: str) -> Outcome:
        now = time.monotonic()
        if now >= self._retry_at:
            self._backoff = min(self._backoff * 2, RETRY_MAX) if self._backoff else RETRY_MIN
            self._retry_at = now + self._backoff
        if self._unreachable:
            _LOGGER.debug("Device picture %s: %s", url, reason)
        else:
            self._unreachable = True
            _LOGGER.info(
                "Device pictures: cannot download %s (%s); trying again in %d s",
                url,
                reason,
                self._backoff,
            )
        return Outcome.FAILED

    def _reachable(self) -> None:
        self._backoff = 0.0
        self._retry_at = 0.0
        if self._unreachable:
            self._unreachable = False
            _LOGGER.info("Device pictures: %s answers again", urlsplit(PICTURE_BASE).netloc)
