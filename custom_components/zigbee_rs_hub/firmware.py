"""Firmware of the hub itself and of its NCP, from GitHub releases.

Hub: a hub with the self-update API (`firmware/*`, maintenance feature
`firmware`; a hub 0.6.0 that lists no `maintenance` yet but answers
`firmware/status`) gets an `update` entity. The newest `hub-v*` release of
faronov/zigbee-rs-hub names its images per board in `release-manifest.json`;
the board is the one `firmware/status` names (`board`: the safeboot layouts'
and the Dongle Max's), else it is picked by
the running image (`zrh-donglem`, `tbr-hub`), the edition (`devtools`) and
the PSRAM variant (`hub/system`). A release without a single image for the
hub raises a repair issue (`hub_board_unknown`); the entity's `update_check`
attribute says why nothing is offered. Home Assistant downloads the app image and
checks its SHA-256 against the manifest and `SHA256SUMS`; then:

- A/B slots (the gateways: SONOFF Dongle Max, SLZB-06; docs/dongle-max.md
  "Self-update"): it uploads it in 4 KiB chunks (`firmware/begin`, `chunk`,
  `end`: the hub checks it again and selects it) and reboots the hub
  (`hub/reboot`). The first update of a Dongle Max writes over SONOFF's
  application (`replace_stock`): only with the entry's option.
- The safeboot layout (the Thread BR board's ESP32-S3 from 0.5.0, the lite
  edition's HMG-01 Plus after it; `firmware/status` `method: safeboot`,
  its `board` the manifest entry; docs/safeboot.md): the hub reboots
  into its updater (`firmware/safeboot {for: upload}`), which answers on the
  same address (`GET /status`, `mode: safeboot`); Home Assistant POSTs the
  image to its `/upload` with the API token, follows its status and waits
  for the hub to come back on the new firmware (the hub is away some
  30-90 s). An image that never confirms itself makes the updater put the
  last good release back.

- The Linux hub's own binary (a standalone install with `self_update`;
  `firmware/status` `method: linux`, its `board` `linux-<arch>`): the
  release's `zigbee-rs-hub-<version>-<board>` (an `extra_files` entry with
  its statement in `image-signatures.json`, not a board of the manifest).
  A hub that downloads releases itself (`online`) is asked to
  (`firmware/update {tag}`: it checks the signed manifest and the binary's
  statement with its own keys) and followed until it restarts; one that
  does not (the MIPS builds) gets the binary uploaded with its statement
  (`firmware/begin`, `chunk`, `end`, then `hub/reboot`).

Hubs without the API (the S3 with the 0.4.x tables) get no entity.

Signatures (faronov/zigbee-rs-hub docs/release-signing.md): the release's
`release-manifest.json.sig` is checked with the release keys shipped in this
integration (`release_keys.py`), not with anything from the release itself.
With keys, a release offered must verify (`signed`); an unsigned one, a bad
signature or an unknown key is not offered. Without keys releases are
`unchecked`. The image's SHA-256 then comes from the signed manifest. The
file's signed statement (`image-signatures.json`) goes with the upload
(`release` in `firmware/begin`, `ncp/update/begin`), so the hub checks it
against the keys compiled into its own firmware too. A hub whose updater
has no key (`firmware/status` `trust`; the 0.1.x updaters of hub 0.5.0
and 0.6.0) gets a repair issue: only a USB reflash of the updater gives it
one.

NCP: a hub with the NCP updater (`ncp/*`, maintenance feature
`ncp_update`: the Dongle Max's MG24 through its Gecko bootloader,
docs/dongle-max.md "Replacing the MG24 firmware"; the Thread BR board's H2
through its ROM loader) gets an `update` entity for the radio's firmware
(`network/info` `ncp.fw`: SONOFF's EmberZNet or the zigbee-rs ZRHP NCP). A
newer zigbee-rs NCP (`ncp-v*` releases of faronov/zigbee-rs) is offered only
while the radio runs the zigbee-rs NCP, with the release's Dongle-M
application GBL (`gecko_images`; never its NV clear) or an S3 hub's H2 app
image (`boards[]`: the board `ncp/update/status` `release_board` names, e.g.
`sonoff-zbbridge-pr2-h2-ncp`, else `thread-br-h2-ncp`); any image can be installed with
the service
`zigbee_rs_hub.ncp_update`. Both take a fresh
backup first (backup.py), and the hub keeps its own copy of the network
before it flashes, carries it over and restores it afterwards.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
import hashlib
import json
import logging
import re
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import aiohttp
from awesomeversion import AwesomeVersion, AwesomeVersionException
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
import voluptuous as vol

from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityFeature,
)
from homeassistant.const import CONF_TOKEN, EntityCategory
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.service import async_register_admin_service

from .backup import hub_of_call
from .const import ATTR_CONFIG_ENTRY_ID, CONF_REPLACE_STOCK, DOMAIN, SERVICE_NCP_UPDATE
from .entity import hub_device_info
from .hub import hub_version
from .release_keys import RELEASE_KEYS

if TYPE_CHECKING:
    from .hub import ZigbeeRsHub

_LOGGER = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"
HUB_REPOSITORY = "faronov/zigbee-rs-hub"
HUB_TAG_PREFIX = "hub-v"
NCP_REPOSITORY = "faronov/zigbee-rs"
NCP_TAG_PREFIX = "ncp-v"
MANIFEST = "release-manifest.json"
SIGNATURE = "release-manifest.json.sig"
IMAGES = "image-signatures.json"
SUMS = "SHA256SUMS"
SIGNING_DOC = "https://github.com/faronov/zigbee-rs-hub/blob/main/docs/release-signing.md"
SAFEBOOT_DOC = "https://github.com/faronov/zigbee-rs-hub/blob/main/docs/safeboot.md"
SIG_MAX = 4096
API_HEADERS = {
    "Accept": "application/vnd.github+json",
    "User-Agent": "zigbee-rs-hub-home-assistant",
}
RELEASES_TTL = 6 * 3600.0
# `GET /releases` lists each release with all its assets: a hub release has
# some 70 files (hub 0.7.0: 240 KB of JSON). The 1 MiB limit the list was read
# with failed every check once hub 0.7.0 was out (30 releases: 1.28 MB); its
# own limit is the fix. Ten releases (1.22 MB in December 2026) still reach
# the newest final one past a few pre-releases, else `GET /releases/latest`.
RELEASES_PER_PAGE = 10
RELEASES_MAX = 4 * 1024 * 1024
FETCH_TIMEOUT = aiohttp.ClientTimeout(total=300)
CHECK_FIRST = 90.0
CHECK_INTERVAL = timedelta(hours=12)
# Largest files downloaded: a hub app slot, the MG24 image store.
HUB_IMAGE_MAX = 8 * 1024 * 1024
# The Linux hub's binary (some 5-6 MB), and how long its own download may take.
LINUX_IMAGE_MAX = 64 * 1024 * 1024
LINUX_DOWNLOAD = 900.0
NCP_IMAGE_MAX = 1024 * 1024
MANIFEST_MAX = 1024 * 1024
# Decoded bytes per `firmware/chunk` and `ncp/update/chunk`.
CHUNK = 4096
CHUNK_TIMEOUT = 30.0
# `firmware/end` checks the whole image in flash.
END_TIMEOUT = 120.0
# A reboot: the connection drops, then the hub is back.
REBOOT_DOWN = 60.0
REBOOT_UP = 300.0
# The safeboot layout's updater: it answers within this long after the
# hub's reboot; it writes an upload (2.9 MB) in well under this long.
UPDATER_UP = 150.0
UPDATER_UPLOAD_TIMEOUT = aiohttp.ClientTimeout(total=600)
UPDATER_POLL = 2.0
# The MG24 flash: the hub's backup, up to 3 XMODEM uploads, its restart.
FLASH_POLL = 2.0
FLASH_TIMEOUT = 1200.0
# An upload whose `written` does not move for this long was dropped (its
# client is gone); the hub keeps it `uploading` until a reboot.
STALE_UPLOAD = 6.0
STALE_POLL = 2.0
# Aborting an upload after a failure, a disconnect or a cancellation.
ABORT_TIMEOUT = 5.0

REPLACE_STOCK_MESSAGE = (
    "This first update of the hub writes over SONOFF's firmware in the other app slot: "
    "afterwards the way back to SONOFF's firmware is USB only (SONOFF Dongle Flasher or "
    "a flash backup). To allow it, turn on 'Allow the first hub update to replace "
    "SONOFF's firmware' (Settings > Devices & services > zigbee-rs hub > Configure > "
    "Hub firmware), then install again."
)

_VERSION = re.compile(r"\d+(?:\.\d+)+")
_VERSION_PRE = re.compile(r"\d+(?:\.\d+)+(?:-[0-9A-Za-z.]+)?")


def version_of(text: Any, pre_release: bool = False) -> str | None:
    """The first dotted version in a firmware string (`EmberZNet 7.4.5.0 build 397`).

    With `pre_release`, a suffix stays (`0.1.4-rc.1`): the zigbee-rs NCP
    reports its release version verbatim, so that the final release is newer.
    """
    if not isinstance(text, str):
        return None
    m = (_VERSION_PRE if pre_release else _VERSION).search(text)
    return m.group(0) if m else None


def image_family(version: Any) -> str | None:
    """The image name of an app version: `zrh-donglem-0.4.1` → `zrh-donglem`."""
    if not isinstance(version, str):
        return None
    m = re.match(r"^(.*?)[-_ ]v?\d+\.\d+", version.strip())
    return m.group(1) if m and m.group(1) else None


def _features(board: dict[str, Any]) -> set[str]:
    f = board.get("features")
    if isinstance(f, str):
        return {x.strip() for x in f.split(",") if x.strip()}
    return {str(x) for x in f} if isinstance(f, list) else set()


def pick_hub_board(
    manifest: dict[str, Any],
    family: str | None,
    devtools: bool,
    psram: str | None,
    board_id: str | None = None,
) -> dict[str, Any] | None:
    """The manifest's board entry of this hub's image, or `None` when not exactly one.

    `board_id` (`firmware/status` `board`, e.g. `thread-br-s3-hub-4mb-opi`)
    names it; without it the image family, edition and PSRAM variant pick it.
    """
    if board_id:
        boards = [
            b
            for b in manifest.get("boards") or []
            if isinstance(b, dict)
            and b.get("id") == board_id
            and isinstance((b.get("files") or {}).get("app"), dict)
        ]
        return boards[0] if len(boards) == 1 else None
    if not family:
        return None
    boards = [
        b
        for b in manifest.get("boards") or []
        if isinstance(b, dict)
        and b.get("firmware") == family
        and isinstance((b.get("files") or {}).get("app"), dict)
        and ("dev" in _features(b)) == devtools
    ]
    if psram:
        boards = [b for b in boards if b.get("psram") in (None, psram)]
    return boards[0] if len(boards) == 1 else None


# The Dongle-M's MG24 in a zigbee-rs NCP release (`gecko_images[].id`).
NCP_BOARD_IDS = frozenset({"sonoff-dongle-m-mg24-ncp"})
NCP_CHIP_FAMILY = "EFR32MG24"
# An S3 hub's H2 (`ncp/update/status` `chip`) in a release's `boards[]`: the
# board the hub names (`ncp/update/status` `release_board`, hub 0.7.0: the
# ZBBridge-PR2's 2 MB H2 is `sonoff-zbbridge-pr2-h2-ncp`), else the Thread BR
# board's (hubs before 0.7.0 name none).
H2_CHIP = "ESP32-H2"
H2_BOARD_ID = "thread-br-h2-ncp"
# The H2 image's other files, uploaded after its app (`ncp/update/begin` `part`).
H2_PARTS = ("bootloader", "partition_table", "otadata")


def h2_release_board(status: Any) -> str:
    """The release board of the hub's H2 from `ncp/update/status`."""
    board = status.get("release_board") if isinstance(status, dict) else None
    return board if isinstance(board, str) and board else H2_BOARD_ID


def pick_h2_image(manifest: dict[str, Any], board_id: str = H2_BOARD_ID) -> dict[str, Any] | None:
    """The H2 app image of `board_id` in a zigbee-rs NCP release manifest.

    From `boards[]`: the board's `files.app` (the hub writes the app slot
    through the H2's ROM loader), with its `parts`: the board's
    `bootloader`, `partition_table` and `otadata` files (those the release
    has), uploaded after the app (hub API 1.15 refuses an app alone when the
    radio's running firmware does not fit its flash; the hub writes a
    bootloader or table only when it differs from the radio's, and a blank
    otadata when none is uploaded); `None` unless exactly one.
    """
    found = []
    for b in manifest.get("boards") or []:
        if not isinstance(b, dict) or b.get("id") != board_id:
            continue
        f = (b.get("files") or {}).get("app") if isinstance(b.get("files"), dict) else None
        if not isinstance(f, dict) or not isinstance(f.get("name"), str):
            continue
        version = b.get("app_version")
        parts = []
        for role in H2_PARTS:
            p = b["files"].get(role)
            if isinstance(p, dict) and isinstance(p.get("name"), str):
                parts.append(
                    {
                        "role": role,
                        "name": p["name"],
                        "size": p.get("size"),
                        "sha256": p.get("sha256"),
                    }
                )
        found.append(
            {
                "name": f["name"],
                "size": f.get("size"),
                "sha256": f.get("sha256"),
                "board": board_id,
                "role": "app",
                "version": version if isinstance(version, str) and version else None,
                "parts": parts,
            }
        )
    return found[0] if len(found) == 1 else None


def pick_ncp_image(manifest: dict[str, Any]) -> dict[str, Any] | None:
    """The Dongle-M's MG24 application GBL in a zigbee-rs NCP release manifest.

    From `gecko_images[]`: the Dongle-M's board, chip family EFR32MG24 and
    `kind: application` only (never `maintenance`: the NV clear erases the
    network); `None` unless exactly one. The file's `name`, `size` and
    `sha256`, its `board` and `version` (`app_version`).
    """
    found = []
    for g in manifest.get("gecko_images") or []:
        if not isinstance(g, dict):
            continue
        f = g.get("file")
        if (
            g.get("kind") != "application"
            or str(g.get("chip_family") or "").upper() != NCP_CHIP_FAMILY
            or g.get("id") not in NCP_BOARD_IDS
            or not isinstance(f, dict)
            or not isinstance(f.get("name"), str)
            or not f["name"].endswith(".gbl")
        ):
            continue
        version = g.get("app_version")
        found.append(
            {
                "name": f["name"],
                "size": f.get("size"),
                "sha256": f.get("sha256"),
                "board": g["id"],
                "role": "file",
                "version": version if isinstance(version, str) and version else None,
            }
        )
    return found[0] if len(found) == 1 else None


def statement_fields(text: str) -> dict[str, str]:
    """The `key value` lines of a release statement (`zigbee-rs-release-image 1` first)."""
    lines = text.split("\n")
    if not lines or lines[0] != "zigbee-rs-release-image 1":
        return {}
    return dict(line.split(" ", 1) for line in lines[1:] if " " in line)


def older(offered: str | None, installed: str | None) -> bool | None:
    """`offered` is older than `installed`.

    `None`: one is missing or they do not compare (the caller offers the
    release and logs why it could not tell).
    """
    if not offered or not installed:
        return None
    try:
        return AwesomeVersion(offered) < AwesomeVersion(installed)
    except AwesomeVersionException:
        return None


def no_older(entity: str, rel: Release, offered: str | None, installed: str | None) -> str | None:
    """Why `rel` is not offered: older than the installed firmware.

    `None`: offered (also when the versions do not compare: logged).
    """
    is_older = older(offered, installed)
    if is_older is None:
        _LOGGER.debug(
            "%s: %s (%s) not compared with the installed %r: offered",
            entity,
            rel.tag,
            offered,
            installed,
        )
        return None
    return f"{rel.tag} is older than the installed {installed}: not offered" if is_older else None


def trusted_keys() -> list[bytes]:
    """The release keys of this integration (`release_keys.py`), raw."""
    return [bytes.fromhex(k) for k in RELEASE_KEYS]


def key_id(raw: bytes) -> str:
    """A key's id: the first 8 bytes of the SHA-256 of its raw 32 bytes, hex."""
    return hashlib.sha256(raw).digest()[:8].hex()


class SignatureError(HomeAssistantError):
    """A signature that does not verify, or one by a key this integration does not trust."""


def verify_detached(data: bytes, sig: Any, keys: Sequence[bytes], what: str) -> str:
    """The id of the trusted key whose signature `sig` of `data` verifies.

    `sig` is a detached signature object as `release-manifest.json.sig`:
    `{"alg": "ed25519", "key_id": "<16 hex digits>", "signature": "<base64>"}`.
    """
    if not isinstance(sig, dict) or sig.get("alg") != "ed25519":
        raise SignatureError(f"{what}: not an Ed25519 signature")
    try:
        raw = base64.b64decode(str(sig.get("signature") or ""), validate=True)
    except (ValueError, binascii.Error) as err:
        raise SignatureError(f"{what}: no base64 signature") from err
    wanted = sig.get("key_id")
    candidates = [k for k in keys if wanted is None or key_id(k) == wanted]
    if not candidates:
        raise SignatureError(
            f"{what}: signed with key {wanted}, which this integration does not trust"
        )
    for k in candidates:
        try:
            Ed25519PublicKey.from_public_bytes(k).verify(raw, data)
        except (InvalidSignature, ValueError):
            continue
        return key_id(k)
    raise SignatureError(f"{what}: the signature does not verify")


@dataclass(frozen=True)
class Signature:
    """A release's signature as checked here: `verified` (with `key_id`), `unsigned` or `unchecked`."""

    state: str
    key_id: str | None = None

    def text(self) -> str:
        """For a release summary."""
        if self.state == "verified":
            return f"signed, release key {self.key_id}"
        if self.state == "unchecked":
            return "signature not checked: this integration has no release key"
        return "unsigned"


@dataclass(frozen=True)
class Release:
    """One GitHub release."""

    tag: str
    version: str
    name: str
    notes: str
    url: str
    assets: dict[str, str]


async def download(
    session: aiohttp.ClientSession, url: str, size_max: int, headers: dict[str, str] | None = None
) -> bytes:
    """GET `url`, at most `size_max` bytes."""
    return bytes(await _get(session, url, size_max, headers))


async def _get(
    session: aiohttp.ClientSession, url: str, size_max: int, headers: dict[str, str] | None = None
) -> bytearray:
    """GET `url`, at most `size_max` bytes (not copied: for JSON read at once)."""
    data = bytearray()
    try:
        async with session.get(url, timeout=FETCH_TIMEOUT, headers=headers) as resp:
            resp.raise_for_status()
            if resp.content_length is not None and resp.content_length > size_max:
                raise HomeAssistantError(f"{url}: {resp.content_length} B, more than {size_max}")
            async for chunk in resp.content.iter_chunked(64 * 1024):
                data += chunk
                if len(data) > size_max:
                    raise HomeAssistantError(f"{url}: more than {size_max} B")
    except (aiohttp.ClientError, TimeoutError) as err:
        raise HomeAssistantError(f"download of {url} failed: {err}") from err
    return data


async def _get_json(
    session: aiohttp.ClientSession, url: str, size_max: int, missing: bool = False
) -> Any:
    """A GitHub API document, parsed in the executor (a releases list is over 1 MB).

    `missing`: `None` when there is none (404).
    """
    try:
        raw = await _get(session, url, size_max, API_HEADERS)
    except HomeAssistantError as err:
        cause = err.__cause__
        if missing and isinstance(cause, aiohttp.ClientResponseError) and cause.status == 404:
            return None
        raise
    try:
        return await asyncio.get_running_loop().run_in_executor(None, json.loads, raw)
    except ValueError as err:
        raise HomeAssistantError(f"{url}: {err}") from err


class Releases:
    """The newest release of a repository whose tags start with a prefix (cached)."""

    def __init__(self, session: aiohttp.ClientSession, repository: str, prefix: str) -> None:
        """Releases of `repository` tagged `prefix*`."""
        self.session = session
        self.repository = repository
        self.prefix = prefix
        self._latest: tuple[float, Release | None] | None = None
        self._files: dict[tuple[str, str], Any] = {}

    async def latest(self, force: bool = False) -> Release | None:
        """The newest release that is neither a draft nor a pre-release."""
        if (
            not force
            and self._latest is not None
            and time.monotonic() - self._latest[0] < RELEASES_TTL
        ):
            return self._latest[1]
        base = f"{GITHUB_API}/repos/{self.repository}/releases"
        items = await _get_json(self.session, f"{base}?per_page={RELEASES_PER_PAGE}", RELEASES_MAX)
        best: Release | None = None
        for r in items if isinstance(items, list) else []:
            rel = self._final(r)
            if rel is None:
                continue
            try:
                if best is None or AwesomeVersion(rel.version) > AwesomeVersion(best.version):
                    best = rel
            except AwesomeVersionException:
                continue
        if best is None:
            # Pre-releases (or another prefix's releases) fill the page: GitHub's latest
            # release, when it is one of this prefix.
            latest = await _get_json(self.session, f"{base}/latest", RELEASES_MAX, missing=True)
            best = self._final(latest)
        self._latest = (time.monotonic(), best)
        return best

    def _final(self, r: Any) -> Release | None:
        """A release of the API, unless a draft, a pre-release or another prefix's."""
        if not isinstance(r, dict) or r.get("draft") or r.get("prerelease"):
            return None
        tag = r.get("tag_name")
        if not isinstance(tag, str) or not tag.startswith(self.prefix):
            return None
        return Release(
            tag=tag,
            version=tag[len(self.prefix) :],
            name=str(r.get("name") or tag),
            notes=str(r.get("body") or ""),
            url=str(r.get("html_url") or ""),
            assets={
                a["name"]: a["browser_download_url"]
                for a in r.get("assets") or []
                if isinstance(a, dict)
                and isinstance(a.get("name"), str)
                and isinstance(a.get("browser_download_url"), str)
            },
        )

    async def _asset(self, rel: Release, name: str, size_max: int = MANIFEST_MAX) -> bytes:
        url = rel.assets.get(name)
        if url is None:
            raise HomeAssistantError(f"{rel.tag} has no {name}")
        return await download(self.session, url, size_max)

    async def manifest_bytes(self, rel: Release) -> bytes:
        """The release's `release-manifest.json` as published (what its signature covers)."""
        key = (rel.tag, f"{MANIFEST}:raw")
        if key not in self._files:
            self._files[key] = await self._asset(rel, MANIFEST)
        return self._files[key]

    async def manifest(self, rel: Release) -> dict[str, Any]:
        """The release's `release-manifest.json`."""
        key = (rel.tag, MANIFEST)
        if key not in self._files:
            try:
                data = json.loads(await self.manifest_bytes(rel))
            except ValueError as err:
                raise HomeAssistantError(f"{rel.tag} {MANIFEST}: {err}") from err
            self._files[key] = data if isinstance(data, dict) else {}
        return self._files[key]

    async def signature(self, rel: Release) -> Signature:
        """The manifest's signature, checked with this integration's keys.

        `SignatureError`: it does not verify, or names a key not trusted here.
        """
        keys = trusted_keys()
        if not keys:
            return Signature("unchecked")
        if SIGNATURE not in rel.assets:
            return Signature("unsigned")
        key = (rel.tag, SIGNATURE)
        if key not in self._files:
            try:
                sig = json.loads(await self._asset(rel, SIGNATURE, SIG_MAX))
            except ValueError as err:
                raise SignatureError(f"{rel.tag} {SIGNATURE}: {err}") from err
            self._files[key] = sig
        kid = verify_detached(
            await self.manifest_bytes(rel), self._files[key], keys, f"{rel.tag} {SIGNATURE}"
        )
        # The signature covers the manifest, not the release it is attached to: an old signed
        # manifest under a newer tag (or another repository's) is refused.
        manifest = await self.manifest(rel)
        if manifest.get("tag") != rel.tag or manifest.get("repository") != self.repository:
            raise SignatureError(
                f"{rel.tag}: the signed manifest is {manifest.get('tag')!r} of "
                f"{manifest.get('repository')!r}, not {rel.tag} of {self.repository}"
            )
        return Signature("verified", kid)

    async def statement(
        self, rel: Release, board: str, role: str, name: str, sha256: Any = None
    ) -> dict[str, Any] | None:
        """The signed statement of the file `name` (`board`, `role`), or `None`.

        From the release's `image-signatures.json`, for the hub's own check of
        the upload (`release`); checked here first: its lines must name this
        repository, the release's tag, `board`, `role`, `name` (and `sha256`
        when given), and its signature must verify when this integration has
        keys (`SignatureError`). `None`: the release has none.
        """
        if IMAGES not in rel.assets:
            return None
        key = (rel.tag, IMAGES)
        if key not in self._files:
            try:
                doc = json.loads(await self._asset(rel, IMAGES))
            except ValueError as err:
                raise SignatureError(f"{rel.tag} {IMAGES}: {err}") from err
            self._files[key] = doc if isinstance(doc, dict) else {}
        for entry in self._files[key].get("images") or []:
            if (
                isinstance(entry, dict)
                and entry.get("board") == board
                and entry.get("role") == role
                and entry.get("name") == name
                and isinstance(entry.get("statement"), str)
                and f"\nname {name}\n" in entry["statement"]
            ):
                lines = statement_fields(entry["statement"])
                wanted = {
                    "repository": self.repository,
                    "tag": rel.tag,
                    "board": board,
                    "role": role,
                    "name": name,
                } | ({"sha256": sha256.lower()} if isinstance(sha256, str) else {})
                wrong = [k for k, v in wanted.items() if lines.get(k) != v]
                if wrong:
                    raise SignatureError(
                        f"{rel.tag} {IMAGES}: the statement of {name} names another "
                        + ", ".join(f"{k} ({lines.get(k)!r})" for k in wrong)
                    )
                if keys := trusted_keys():
                    verify_detached(
                        entry["statement"].encode(),
                        entry.get("signature"),
                        keys,
                        f"{rel.tag} {IMAGES}: {name}",
                    )
                return {"statement": entry["statement"], "signature": entry.get("signature")}
        return None

    async def sums(self, rel: Release) -> dict[str, str]:
        """The release's `SHA256SUMS`: file name → SHA-256."""
        key = (rel.tag, SUMS)
        if key not in self._files:
            text = (await self._asset(rel, SUMS)).decode(errors="replace")
            sums = {}
            for line in text.splitlines():
                parts = line.split()
                if len(parts) == 2 and len(parts[0]) == 64:
                    sums[parts[1].lstrip("*")] = parts[0].lower()
            self._files[key] = sums
        return self._files[key]

    async def fetch(
        self, rel: Release, name: str, size_max: int, sha256: Any, verified: bool = False
    ) -> bytes:
        """A release file, checked against the manifest's SHA-256 and `SHA256SUMS`.

        `verified` (the manifest's signature verified): against the signed manifest's SHA-256
        alone, which must be there; the unsigned `SHA256SUMS` is not used.
        """
        if verified:
            if not isinstance(sha256, str) or len(sha256) != 64:
                raise HomeAssistantError(
                    f"{name}: {rel.tag}'s signed manifest has no SHA-256 for it"
                )
            data = await self._asset(rel, name, size_max)
            if hashlib.sha256(data).hexdigest() != sha256.lower():
                raise HomeAssistantError(
                    f"{name}: the download's SHA-256 differs from the signed manifest"
                )
            return data
        listed = (await self.sums(rel)).get(name)
        if listed is None:
            raise HomeAssistantError(f"{name} is not in {rel.tag}'s {SUMS}")
        if isinstance(sha256, str) and sha256.lower() != listed:
            raise HomeAssistantError(f"{name}: {rel.tag}'s manifest and {SUMS} differ")
        data = await self._asset(rel, name, size_max)
        if hashlib.sha256(data).hexdigest() != listed:
            raise HomeAssistantError(f"{name}: the download's SHA-256 differs from {SUMS}")
        return data


def releases_for(hass: HomeAssistant, repository: str, prefix: str) -> Releases:
    """The shared release cache of a repository (one GitHub request for every hub)."""
    cache: dict[tuple[str, str], Releases] = hass.data.setdefault(f"{DOMAIN}_releases", {})
    key = (repository, prefix)
    if key not in cache:
        cache[key] = Releases(async_get_clientsession(hass), repository, prefix)
    return cache[key]


# Hub requests and the restart.


async def upload(
    hub: ZigbeeRsHub, prefix: str, data: bytes, chunk: int, progress: Callable[[float], None]
) -> None:
    """`<prefix>/chunk` requests for all of `data`, in order."""
    chunk = max(1, min(chunk, CHUNK))
    offset = 0
    while offset < len(data):
        end = min(offset + chunk, len(data))
        await hub.async_request(
            f"{prefix}/chunk",
            timeout=CHUNK_TIMEOUT,
            offset=offset,
            data=base64.b64encode(data[offset:end]).decode(),
        )
        offset = end
        progress(offset / len(data))


async def _until(hub: ZigbeeRsHub, cond: Callable[[], bool], timeout: float) -> None:
    """Until `cond` holds; checked whenever the hub's connection changes."""
    if cond():
        return
    event = asyncio.Event()

    @callback
    def changed() -> None:
        if cond():
            event.set()

    remove = hub.add_hub_listener(changed)
    try:
        async with asyncio.timeout(timeout):
            await event.wait()
    finally:
        remove()


async def wait_for_restart(hub: ZigbeeRsHub, client: Any, down: float = REBOOT_DOWN) -> None:
    """The connection `client` drops (within `down` s), then the hub is back on a new one."""
    try:
        await _until(hub, lambda: hub.client is not client or not hub.connected, down)
    except TimeoutError as err:
        raise HomeAssistantError("the hub did not restart") from err
    await wait_until_back(hub, client)


async def wait_until_back(hub: ZigbeeRsHub, client: Any) -> None:
    """The hub is connected again, on another connection than `client`."""
    try:
        await _until(hub, lambda: hub.client is not client and hub.connected, REBOOT_UP)
    except TimeoutError as err:
        raise HomeAssistantError(f"the hub did not come back within {REBOOT_UP:.0f} s") from err


def updater_url(hub: ZigbeeRsHub, path: str) -> str:
    """`path` at the root of the hub's HTTP address (the safeboot updater serves the same one)."""
    u = urlsplit(hub.url)
    return f"{'https' if u.scheme == 'wss' else 'http'}://{u.netloc}{path}"


async def updater_status(session: aiohttp.ClientSession, hub: ZigbeeRsHub) -> dict[str, Any] | None:
    """The safeboot updater's `GET /status`, or `None` (the hub itself, or nothing, answers)."""
    try:
        async with session.get(
            updater_url(hub, "/status"), timeout=aiohttp.ClientTimeout(total=5)
        ) as resp:
            if resp.status != 200:
                return None
            data = await resp.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("mode") == "safeboot" else None


async def async_install_via_updater(
    hub: ZigbeeRsHub, data: bytes, progress: Callable[[float], None]
) -> None:
    """Install `data` through the hub's updater (the safeboot layout, docs/safeboot.md).

    The hub reboots into its updater (`firmware/safeboot`), which takes the
    image on `POST /upload` (the API token), checks and selects it and boots
    the hub on trial; then the hub is waited for on a new connection.
    `progress`: the upload, 0 to 1.
    """
    session = async_get_clientsession(hub.hass)
    client = hub.client
    await hub.async_request("firmware/safeboot", **{"for": "upload"})
    try:
        async with asyncio.timeout(UPDATER_UP):
            while True:
                state = await updater_status(session, hub)
                if state is not None:
                    break
                await asyncio.sleep(UPDATER_POLL)
    except TimeoutError as err:
        raise HomeAssistantError(
            f"the hub's updater did not answer on {updater_url(hub, '/status')} within "
            f"{UPDATER_UP:.0f} s (it waits there for 10 minutes, then boots the hub again)"
        ) from err
    _LOGGER.info(
        "The updater of %s (%s) takes the image", hub.url, state.get("safeboot") or "safeboot"
    )
    sha = hashlib.sha256(data).hexdigest()

    async def body() -> Any:
        step = 16 * 1024
        for at in range(0, len(data), step):
            yield data[at : at + step]
            progress(min(at + step, len(data)) / len(data))

    try:
        async with session.post(
            updater_url(hub, "/upload"),
            data=body(),
            headers={
                "Authorization": f"Bearer {hub.entry.data[CONF_TOKEN]}",
                "Content-Length": str(len(data)),
                "Content-Type": "application/octet-stream",
                "X-Image-Sha256": sha,
            },
            timeout=UPDATER_UPLOAD_TIMEOUT,
        ) as resp:
            text = await resp.text()
            if resp.status != 200:
                raise HomeAssistantError(f"the updater refused the image ({resp.status}): {text}")
    except (aiohttp.ClientError, TimeoutError) as err:
        raise HomeAssistantError(f"upload to the hub's updater failed: {err}") from err
    progress(1.0)
    await wait_until_back(hub, client)


async def async_ncp_flash(
    hub: ZigbeeRsHub,
    data: bytes,
    *,
    foreign: bool = False,
    force: bool = False,
    restore: bool = True,
    upload_only: bool = False,
    progress: Callable[[float], None] | None = None,
    release: dict[str, Any] | None = None,
    parts: list[tuple[str, bytes, dict[str, Any] | None]] | None = None,
) -> dict[str, Any]:
    """Upload a GBL to the hub's MG24 image store and flash it (`ncp/update/*`).

    The image is uploaded and checked by the hub first; then a fresh
    backup of the running network goes into Home Assistant (refused
    without one, unless `force`), and the hub flashes, carrying the network
    over (it keeps its own backup first). `progress` gets 0 to 1: the upload
    is the first tenth, the XMODEM transfer the rest. `release`: the file's
    signed statement (the hub checks it); without one the upload is a local
    one (`authenticity: unauthenticated`). `parts`: an H2 image's other files
    (`part`, data, statement), uploaded after the app into the same set.
    """

    def report(x: float) -> None:
        if progress is not None:
            progress(x)

    status = await hub.async_request("ncp/update/status")
    if not isinstance(status, dict):
        raise HomeAssistantError("ncp/update/status: no answer")
    if (status.get("job") or {}).get("running"):
        raise HomeAssistantError("the hub is flashing the NCP already")
    if (status.get("store") or {}).get("available") is False:
        raise HomeAssistantError(
            "the hub's MG24 image store is not available: it needs the claimed files "
            "region (the hub's data are in RAM only; storage/status)"
        )
    sha = hashlib.sha256(data).hexdigest()
    try:
        begin = await hub.async_request(
            "ncp/update/begin",
            size=len(data),
            sha256=sha,
            **({"release": release} if release else {}),
        )
        await upload(
            hub,
            "ncp/update",
            data,
            int((begin or {}).get("chunk") or CHUNK),
            lambda x: report(x / 10),
        )
        image = await hub.async_request("ncp/update/end", timeout=END_TIMEOUT)
        for part, pdata, statement in parts or []:
            begin = await hub.async_request(
                "ncp/update/begin",
                size=len(pdata),
                sha256=hashlib.sha256(pdata).hexdigest(),
                part=part,
                **({"release": statement} if statement else {}),
            )
            await upload(
                hub, "ncp/update", pdata, int((begin or {}).get("chunk") or CHUNK), lambda _x: None
            )
            await hub.async_request("ncp/update/end", timeout=END_TIMEOUT)
    except BaseException:
        # Also on a disconnect or a cancellation (best effort).
        await _quiet(hub, "ncp/update/abort")
        raise
    if not isinstance(image, dict):
        image = {}
    if upload_only:
        return {"image": image, "flashed": False}
    if image.get("kind") != "zrhp" and not foreign:
        raise ServiceValidationError(
            f"the image is not a zigbee-rs ZRHP NCP application ({image.get('kind')}: "
            f"{image.get('known') or 'EmberZNet, another firmware or a maintenance image'}): "
            "the hub then runs on whatever the MG24 answers. Set foreign to flash it."
        )
    if hub.network.get("state") == "up":
        try:
            await hub.backups.async_backup("before_ncp_update")
        except HomeAssistantError as err:
            if not force:
                raise HomeAssistantError(
                    f"no fresh backup of the network, the NCP is not flashed: {err}"
                ) from err
            _LOGGER.warning("Flashing the NCP of %s without a fresh backup: %s", hub.url, err)
    client = hub.client
    await hub.async_request(
        "ncp/update/start", confirm=True, foreign=foreign, force=force, restore=restore
    )
    _LOGGER.info(
        "The hub at %s flashes its NCP (%s)", hub.url, image.get("fw") or image.get("kind")
    )
    final = await _follow_flash(hub, client, report)
    update = final.get("update") if isinstance(final.get("update"), dict) else {}
    if update.get("phase") not in (None, "done"):
        raise HomeAssistantError(
            f"NCP update {update.get('phase')}: {update.get('message') or final.get('job')}"
        )
    if update.get("restore") == "failed":
        raise HomeAssistantError(
            "the radio runs the new firmware, but the network was not put back onto it: "
            f"{update.get('restore_message')}. The hub keeps the network: retry with its web "
            "UI's Restore network (ncp/update/restore) or restore_backup"
        )
    return {"image": image, "flashed": True, "update": update}


async def _quiet(hub: ZigbeeRsHub, req_type: str) -> None:
    try:
        await hub.async_request(req_type, timeout=ABORT_TIMEOUT)
    except HomeAssistantError as err:
        _LOGGER.debug("%s: %s", req_type, err)


async def _upload_advances(hub: ZigbeeRsHub, status: dict[str, Any]) -> bool:
    """Whether the hub's firmware upload in `status` (`uploading`) goes on.

    An upload whose client went away (a dropped connection, an install
    cancelled before its abort reached the hub) stays `uploading` until the
    hub reboots: its `written` no longer moves.
    """
    written = status.get("written")
    deadline = time.monotonic() + STALE_UPLOAD
    while time.monotonic() < deadline:
        await asyncio.sleep(STALE_POLL)
        now = await hub.async_request("firmware/status")
        if not isinstance(now, dict) or now.get("state") != "uploading":
            return False
        if now.get("written") != written:
            return True
    return False


async def _follow_flash(
    hub: ZigbeeRsHub, client: Any, report: Callable[[float], None]
) -> dict[str, Any]:
    """Follow `ncp/update/status` until the flash and the network's restore ended.

    The flash job ends with a restart of the hub (on the new firmware); a
    job that failed before it reports `failed` and the hub keeps running.
    After the restart the hub restores the network once the NCP's session
    is up (`update.restore`: `wanted`, `pending`, then `done` or `failed`).
    """
    try:
        async with asyncio.timeout(FLASH_TIMEOUT):
            while True:
                await asyncio.sleep(FLASH_POLL)
                if hub.client is not client or not hub.connected:
                    await wait_until_back(hub, client)
                    report(1.0)
                    return await _restored(hub)
                try:
                    status = await hub.async_request("ncp/update/status")
                except HomeAssistantError:
                    continue
                job = (status or {}).get("job") or {}
                if job.get("running"):
                    if total := job.get("total") or 0:
                        report(0.1 + 0.9 * min(job.get("sent") or 0, total) / total)
                elif job.get("phase") == "failed":
                    raise HomeAssistantError(f"NCP update failed: {job.get('message')}")
    except TimeoutError as err:
        raise HomeAssistantError(
            f"the NCP update did not end within {FLASH_TIMEOUT:.0f} s (ncp/update/status)"
        ) from err


async def _restored(hub: ZigbeeRsHub) -> dict[str, Any]:
    """The update state once the network's restore onto the new NCP ended."""
    status: dict[str, Any] = {}
    async with asyncio.timeout(REBOOT_UP):
        while True:
            try:
                answer = await hub.async_request("ncp/update/status")
            except HomeAssistantError:
                if not hub.connected:
                    raise
                answer = None
            if isinstance(answer, dict):
                status = answer
                update = status.get("update") if isinstance(status.get("update"), dict) else {}
                if not status.get("restoring") and update.get("restore") not in (
                    "wanted",
                    "pending",
                ):
                    return status
            await asyncio.sleep(FLASH_POLL)


# The updater's trust (firmware/status `trust`).


def updater_trust(status: dict[str, Any]) -> str | None:
    """`keyed`, `keyless`, `other_keys` or `unknown` for a hub on the safeboot layout; `None` otherwise.

    A hub that reports no `trust` (0.6.0 and earlier) runs a 0.1.x updater, which has no key.
    `unknown` (API 1.14): the updater is being installed or broken, its keys cannot be read now.
    """
    if status.get("method") != "safeboot":
        return None
    trust = status.get("trust")
    if isinstance(trust, dict) and trust.get("updater") in (
        "keyed",
        "keyless",
        "other_keys",
        "unknown",
    ):
        return trust["updater"]
    return "keyless"


def updater_state(status: dict[str, Any]) -> str | None:
    """`firmware/status` `updater.state` (API 1.14: `ok`, `installing`, `broken`); `None` before."""
    updater = status.get("updater")
    state = updater.get("state") if isinstance(updater, dict) else None
    return state if isinstance(state, str) else None


# The updater's file suffix, chip and `factory` offset per release board (zigbee-rs-hub
# docs/release-signing.md, "Hubs installed before signing").
UPDATER_FILES = (
    ("thread-br-s3-hub-8mb", "8mb", "esp32s3", "0x20000"),
    ("thread-br-s3-hub-4mb", "4mb", "esp32s3", "0x10000"),
    ("hmg01-plus", "lite", "esp32", "0x10000"),
    ("zbbridge-pro", "zbbp", "esp32", "0x10000"),
    ("avatto-gw90", "gw90", "esp32", "0x10000"),
    ("eachen-zb-gw03", "gw03", "esp32", "0x10000"),
    ("sonoff-zbbridge-pr2", "pr2", "esp32s3", "0x10000"),
)


def updater_reflash(board: str) -> dict[str, str]:
    """The repair issue's placeholders for writing only the updater of `board` over USB."""
    for prefix, suffix, chip, offset in UPDATER_FILES:
        if board.startswith(prefix):
            return {"chip": chip, "offset": offset, "file": f"zrh-safeboot-VERSION-{suffix}.bin"}
    return {"chip": "CHIP", "offset": "FACTORY_OFFSET", "file": "zrh-safeboot-VERSION-BOARD.bin"}


@callback
def updater_issue(hass: HomeAssistant, hub: ZigbeeRsHub, status: dict[str, Any]) -> None:
    """A repair issue while the hub's updater cannot check release signatures, or is broken.

    A hub after 0.7.1 reports its updater's install (`updater.state`): while it
    is written (`installing`) its keys are not known and nothing is raised; an
    install cut short (`broken`) raises its own issue, which the next install
    from Settings > Firmware ends. Otherwise only a reflash (USB, or the hub's
    install of the updater) changes a keyless one; the issue goes once it can.
    """
    issue_id = f"updater_keyless_{hub.entry.entry_id}"
    broken_id = f"updater_broken_{hub.entry.entry_id}"
    install = updater_state(status)
    if install == "broken":
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        ir.async_create_issue(
            hass,
            DOMAIN,
            broken_id,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="updater_broken",
            translation_placeholders={
                "hub": hub.entry.title,
                "board": str(status.get("board") or "unknown"),
                "message": str((status.get("updater") or {}).get("message") or ""),
            },
            learn_more_url=f"{SAFEBOOT_DOC}#updating-the-updater",
        )
        return
    ir.async_delete_issue(hass, DOMAIN, broken_id)
    state = updater_trust(status)
    if install == "installing" or state in (None, "keyed", "unknown"):
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="updater_keyless" if state == "keyless" else "updater_other_keys",
        translation_placeholders={
            "hub": hub.display_name,
            "updater": str(status.get("safeboot") or "unknown"),
            "board": str(status.get("board") or "unknown"),
            **updater_reflash(str(status.get("board") or "")),
        },
        learn_more_url=f"{SIGNING_DOC}#hubs-installed-before-signing-keyless-updaters",
    )


def board_issue_id(hub: ZigbeeRsHub) -> str:
    """The repair issue of a hub the newest release has no image for."""
    return f"hub_board_unknown_{hub.entry.entry_id}"


@callback
def board_issue(
    hass: HomeAssistant,
    hub: ZigbeeRsHub,
    rel: Release | None,
    board: str | None,
    family: str | None,
    manifest: dict[str, Any] | None,
) -> None:
    """A repair issue while the newest release has no single image for the hub (`rel`).

    `rel` `None`: it has one (or it was not offered for another reason): no issue.
    """
    issue_id = board_issue_id(hub)
    if rel is None:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    boards = sorted(
        str(b.get("id"))
        for b in (manifest or {}).get("boards") or []
        if isinstance(b, dict) and isinstance((b.get("files") or {}).get("app"), dict)
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="hub_board_unknown",
        translation_placeholders={
            "hub": hub.display_name,
            "board": board or "none",
            "image": family or "unknown",
            "tag": rel.tag,
            "boards": ", ".join(boards) or "none",
        },
        learn_more_url=rel.url or None,
    )


# Entities.


class _FirmwareEntity(UpdateEntity):
    """An update entity on the hub device, refreshed from GitHub twice a day."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, hub: ZigbeeRsHub, key: str, releases: Releases) -> None:
        """Entity `key` of `hub`."""
        self.hub = hub
        self.releases = releases
        self._attr_translation_key = key
        self._attr_unique_id = f"{hub.entry.entry_id}_{key}"
        self._attr_device_info = hub_device_info(hub)
        self._release: Release | None = None
        self._note: str | None = None
        self._logged_note: str | None = None
        self._checked = False
        self._signature: Signature | None = None
        self._apply()

    def _apply(self) -> None:
        raise NotImplementedError

    @property
    def available(self) -> bool:
        """While connected, and during an install.

        The hub is away while its updater takes the image: the progress
        stays visible.
        """
        return self.hub.connected or bool(self._attr_in_progress)

    async def async_added_to_hass(self) -> None:
        """Follow the connection; check GitHub soon, then twice a day."""
        self.async_on_remove(self.hub.add_hub_listener(self._hub_update))
        self.async_on_remove(async_call_later(self.hass, CHECK_FIRST, self._scheduled))
        self.async_on_remove(async_track_time_interval(self.hass, self._scheduled, CHECK_INTERVAL))

    @callback
    def _hub_update(self) -> None:
        self._apply()
        self.async_write_ha_state()

    @callback
    def _scheduled(self, _now: Any) -> None:
        self.hub.entry.async_create_background_task(
            self.hass, self._scheduled_refresh(), f"{DOMAIN} firmware check"
        )

    async def _scheduled_refresh(self) -> None:
        await self.async_refresh()
        self.async_write_ha_state()

    async def async_update(self) -> None:
        """`homeassistant.update_entity`: check GitHub now."""
        await self.async_refresh(force=True)

    async def async_refresh(self, force: bool = False) -> None:
        """Check the releases and the hub."""
        if not self.hub.connected:
            return
        try:
            await self._refresh(force)
        except HomeAssistantError as err:
            self._note = f"Update check failed: {err}"
            # Once per distinct failure: it shows in `update_check`, not as an update.
            log = _LOGGER.debug if self._note == self._logged_note else _LOGGER.warning
            log("Firmware check for %s (%s): %s", self.hub.url, self._attr_translation_key, err)
            self._logged_note = self._note
        else:
            self._logged_note = None
        self._checked = True
        self._apply()

    async def _refresh(self, force: bool) -> None:
        raise NotImplementedError

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The last check's outcome (`update_check`).

        `ok` when it ran (whether a release is offered or none is newer), otherwise why nothing
        is offered; `None` before the first check. An entity offering nothing stays off:
        Settings > Updates lists only entities with an update, this one stays on the hub's
        device page.
        """
        if not self._checked:
            return {"update_check": None}
        return {"update_check": self._note or "ok"}

    async def async_release_notes(self) -> str | None:
        """The GitHub release's notes."""
        return self._release.notes if self._release is not None else None

    async def _check_signature(self, rel: Release) -> bool:
        """Check the release's signature (`_signature`); False when it must not be offered.

        Not offered (the reason in `_note`): a signature that does not verify,
        or none while this integration has keys.
        """
        try:
            self._signature = await self.releases.signature(rel)
        except SignatureError as err:
            self._signature = None
            self._note = f"{err}: not offered"
            return False
        if self._signature.state == "unsigned":
            self._note = (
                f"{rel.tag} is not signed: not offered (install a file by hand only if you trust it; "
                "see the release signing docs)"
            )
            return False
        return True

    @property
    def _verified(self) -> bool:
        """The offered release's manifest signature verified with this integration's keys."""
        return self._signature is not None and self._signature.state == "verified"

    def _with_signature(self, summary: str) -> str:
        return f"{summary} ({self._signature.text()})" if self._signature is not None else summary

    @callback
    def _progress(self, fraction: float) -> None:
        pct = int(fraction * 100)
        if pct != self._attr_update_percentage:
            self._attr_update_percentage = pct
            self.async_write_ha_state()

    def _begin_install(self) -> None:
        self._attr_in_progress = True
        self._attr_update_percentage = None
        self.async_write_ha_state()


class HubFirmwareUpdate(_FirmwareEntity):
    """The hub's own firmware (self-update through `firmware/*`)."""

    _attr_supported_features = (
        UpdateEntityFeature.INSTALL
        | UpdateEntityFeature.PROGRESS
        | UpdateEntityFeature.RELEASE_NOTES
        | UpdateEntityFeature.BACKUP
    )
    _attr_title = "zigbee-rs hub"

    def __init__(self, hub: ZigbeeRsHub) -> None:
        """Entity of `hub`."""
        self._image: dict[str, Any] | None = None
        self._board_id: str | None = None
        self._status: dict[str, Any] = {}
        self._family: str | None = None
        self._missing: tuple[Release, str | None, str | None, dict[str, Any]] | None = None
        super().__init__(
            hub, "hub_firmware", releases_for(hub.hass, HUB_REPOSITORY, HUB_TAG_PREFIX)
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """`update_check`, and the facts the release's image is picked by.

        `board` (`firmware/status`), `image` (the running image's family), `release_board`
        (the release's entry of this hub, `None` when it has none) and `install_method`
        (`safeboot`: through the updater; `slots`: A/B upload).
        """
        board = self._status.get("board")
        return super().extra_state_attributes | {
            "board": board if isinstance(board, str) and board else None,
            "image": self._family,
            "release_board": self._board_id if self._image is not None else None,
            "install_method": (
                (
                    self._status["method"]
                    if self._status.get("method") in ("safeboot", "linux")
                    else "slots"
                )
                if self._status
                else None
            ),
        }

    def _apply(self) -> None:
        installed = hub_version(self.hub.info.get("name"))
        self._attr_installed_version = installed
        rel = self._release
        if rel is not None and self._image is not None:
            self._attr_latest_version = rel.version
            self._attr_release_url = rel.url or None
        else:
            self._attr_latest_version = installed
            self._attr_release_url = rel.url if rel is not None else None
        summary = self._note
        if summary is None and rel is not None and self._image is not None:
            summary = self._with_signature(f"{rel.name}: {self._image['name']}")
            if self._status.get("replaces_stock") and not self.hub.entry.options.get(
                CONF_REPLACE_STOCK
            ):
                summary += " (writes over SONOFF's firmware: allow it in the options first)"
        self._attr_release_summary = summary

    async def _refresh(self, force: bool) -> None:
        # The release with no image for this hub (`hub_board_unknown`), decided by every
        # check: an older release, none, an unsigned one or a failed check raises none.
        self._missing = None
        try:
            await self._check(force)
        finally:
            board_issue(self.hass, self.hub, *(self._missing or (None, None, None, None)))

    async def _check(self, force: bool) -> None:
        self._note = None
        self._image = None
        # The hub's own state first: its updater's repairs follow it even while
        # GitHub cannot be reached (the release lookup below may fail).
        # hub/system carries firmware/status (and the PSRAM variant); a hub that
        # cannot answer it still answers firmware/status.
        try:
            system = await self.hub.async_request("hub/system")
        except HomeAssistantError as err:
            _LOGGER.debug("hub/system of %s: %s", self.hub.url, err)
            system = None
        system = system if isinstance(system, dict) else {}
        status = system.get("firmware")
        if not isinstance(status, dict):
            status = await self.hub.async_request("firmware/status")
        self._status = status if isinstance(status, dict) else {}
        updater_issue(self.hass, self.hub, self._status)
        self._family = image_family(self._status.get("version") or system.get("version"))
        rel = await self.releases.latest(force)
        self._release = rel
        if rel is None:
            self._note = f"No {HUB_TAG_PREFIX}* release of {HUB_REPOSITORY}"
            return
        if not await self._check_signature(rel):
            return
        installed = hub_version(self.hub.info.get("name"))
        if note := no_older(self.hub.url, rel, rel.version, installed):
            self._note = note
            return
        if self._status.get("method") == "linux":
            await self._check_linux(rel)
            return
        build = system.get("build") if isinstance(system.get("build"), dict) else {}
        # The release's board id of this image (`firmware/status` `board`, hub 0.5.0 and
        # newer: the safeboot layouts' and the Dongle Max's); without it the image family,
        # edition and PSRAM variant pick the entry.
        board_id = self._status.get("board")
        board_id = board_id if isinstance(board_id, str) and board_id else None
        manifest = await self.releases.manifest(rel)
        board = pick_hub_board(
            manifest,
            self._family,
            self.hub.info.get("edition") == "devtools",
            build.get("psram") or None,
            board_id,
        )
        if board is None:
            self._note = (
                f"{rel.tag} has no single image for this hub "
                f"(board {board_id or 'not reported'}, image {self._family or 'unknown'})"
            )
            self._missing = (rel, board_id, self._family, manifest)
            return
        self._image = board["files"]["app"]
        self._board_id = board.get("id")

    async def _check_linux(self, rel: Release) -> None:
        """The Linux hub's binary in `rel`: by the hub's own download, or uploaded with its statement."""
        status = self._status
        board = status.get("board")
        if not isinstance(board, str) or not board.startswith("linux-"):
            self._note = f"the Linux hub names no architecture (board {board!r})"
            return
        if status.get("allowed") is False:
            self._note = f"the hub does not update itself: {status.get('why_not')}"
            return
        name = f"zigbee-rs-hub-{rel.version}-{board}"
        if status.get("online"):
            if name not in rel.assets:
                self._note = f"{rel.tag} has no {name}"
                return
            self._image = {"name": name, "linux": "online"}
        else:
            statement = await self.releases.statement(rel, "-", "extra", name)
            if statement is None:
                self._note = f"{rel.tag} has no signed statement of {name}"
                return
            fields = statement_fields(statement["statement"])
            self._image = {
                "name": name,
                "linux": "upload",
                "size": int(fields.get("size") or 0),
                "sha256": fields.get("sha256"),
                "statement": statement,
            }
        self._board_id = board

    async def _install_linux(self, rel: Release, image: dict[str, Any], backup: bool) -> None:
        """The Linux hub's binary: its own download (`firmware/update`) or an upload, then its restart."""
        hub = self.hub
        if backup:
            await hub.backups.async_backup("before_hub_update")
        data = None
        if image["linux"] == "upload":
            # A verified release: the statement's SHA-256 (checked with the keys) is the check.
            data = await self.releases.fetch(
                rel, image["name"], LINUX_IMAGE_MAX, image.get("sha256"), self._verified
            )
        self._begin_install()
        try:
            client = hub.client
            if data is None:
                await hub.async_request("firmware/update", tag=rel.tag)
                deadline = time.monotonic() + LINUX_DOWNLOAD
                while time.monotonic() < deadline:
                    await asyncio.sleep(UPDATER_POLL)
                    if hub.client is not client or not hub.connected:
                        break
                    try:
                        st = await hub.async_request("firmware/status")
                    except HomeAssistantError:
                        break
                    st = st if isinstance(st, dict) else {}
                    if st.get("job") == "failed":
                        raise HomeAssistantError(f"the hub's update failed: {st.get('message')}")
                    if st.get("state") == "ready":
                        break
                    if isinstance(st.get("size"), int) and st["size"] > 0:
                        self._progress(min(1.0, (st.get("written") or 0) / st["size"]))
                else:
                    raise HomeAssistantError("the hub's download did not finish")
            else:
                try:
                    begin = await hub.async_request(
                        "firmware/begin",
                        size=len(data),
                        sha256=hashlib.sha256(data).hexdigest(),
                        release=image["statement"],
                    )
                    await upload(
                        hub,
                        "firmware",
                        data,
                        int((begin or {}).get("chunk") or CHUNK),
                        self._progress,
                    )
                    await hub.async_request("firmware/end", timeout=END_TIMEOUT)
                except BaseException:
                    await _quiet(hub, "firmware/abort")
                    raise
                await hub.async_request("hub/reboot")
            self._attr_update_percentage = None
            self.async_write_ha_state()
            await wait_for_restart(hub, client)
            installed = hub_version(hub.info.get("name"))
            if installed != rel.version:
                raise HomeAssistantError(f"the hub came back with {installed}, not {rel.version}")
        finally:
            self._attr_in_progress = False
            self._attr_update_percentage = None
            self._apply()

    async def _download(self, rel: Release, image: dict[str, Any]) -> bytes:
        data = await self.releases.fetch(
            rel, image["name"], HUB_IMAGE_MAX, image.get("sha256"), self._verified
        )
        if isinstance(image.get("size"), int) and len(data) != image["size"]:
            raise HomeAssistantError(
                f"{image['name']}: {len(data)} B, the manifest says {image['size']}"
            )
        return data

    async def async_install(self, version: str | None, backup: bool, **kwargs: Any) -> None:
        """Download, check, upload, select and reboot into the release's image."""
        rel, image = self._release, self._image
        if rel is None or image is None:
            raise HomeAssistantError(
                self._note or "no hub image to install: check for updates first"
            )
        if version is not None and version != rel.version:
            raise HomeAssistantError(f"only the newest release ({rel.version}) can be installed")
        hub = self.hub
        status = await hub.async_request("firmware/status")
        status = status if isinstance(status, dict) else {}
        if status.get("method") == "linux" and image.get("linux"):
            await self._install_linux(rel, image, backup)
            return
        if status.get("method") == "safeboot":
            if backup:
                await hub.backups.async_backup("before_hub_update")
            data = await self._download(rel, image)
            self._begin_install()
            try:
                await async_install_via_updater(hub, data, self._progress)
                installed = hub_version(hub.info.get("name"))
                if installed != rel.version:
                    raise HomeAssistantError(
                        f"the hub came back with {installed}, not {rel.version}"
                    )
            finally:
                self._attr_in_progress = False
                self._attr_update_percentage = None
                self._apply()
            return
        if status.get("state") == "uploading":
            if await _upload_advances(hub, status):
                raise HomeAssistantError("another firmware upload to the hub is running (web UI?)")
            _LOGGER.info(
                "Aborting a stalled firmware upload on %s (%s of %s B)",
                hub.url,
                status.get("written"),
                status.get("size"),
            )
            await _quiet(hub, "firmware/abort")
        replace = bool(status.get("replaces_stock"))
        if replace and not hub.entry.options.get(CONF_REPLACE_STOCK):
            raise HomeAssistantError(REPLACE_STOCK_MESSAGE)
        if backup:
            await hub.backups.async_backup("before_hub_update")
        data = await self._download(rel, image)
        # The file's signed statement: the hub checks it with the keys compiled into its firmware.
        statement = (
            await self.releases.statement(
                rel, self._board_id, "app", image["name"], image.get("sha256")
            )
            if self._board_id
            else None
        )
        self._begin_install()
        try:
            try:
                begin = await hub.async_request(
                    "firmware/begin",
                    size=len(data),
                    sha256=hashlib.sha256(data).hexdigest(),
                    replace_stock=replace,
                    **({"release": statement} if statement else {}),
                )
                await upload(
                    hub, "firmware", data, int((begin or {}).get("chunk") or CHUNK), self._progress
                )
                end = await hub.async_request("firmware/end", timeout=END_TIMEOUT)
            except BaseException:
                # Also on a disconnect or a cancellation (best effort): an
                # upload left `uploading` would hold up the next install.
                await _quiet(hub, "firmware/abort")
                raise
            _LOGGER.info(
                "%s written to the hub at %s, rebooting", (end or {}).get("version"), hub.url
            )
            self._attr_update_percentage = None
            self.async_write_ha_state()
            client = hub.client
            await hub.async_request("hub/reboot")
            await wait_for_restart(hub, client)
            installed = hub_version(hub.info.get("name"))
            if installed != rel.version:
                raise HomeAssistantError(f"the hub came back with {installed}, not {rel.version}")
        finally:
            self._attr_in_progress = False
            self._attr_update_percentage = None
            self._apply()


class NcpFirmwareUpdate(_FirmwareEntity):
    """The firmware of the hub's radio (NCP), flashed by the hub (`ncp/update/*`)."""

    _attr_supported_features = (
        UpdateEntityFeature.INSTALL
        | UpdateEntityFeature.PROGRESS
        | UpdateEntityFeature.RELEASE_NOTES
    )

    def __init__(self, hub: ZigbeeRsHub) -> None:
        """Entity of `hub`."""
        self._image: dict[str, Any] | None = None
        self._backend: str | None = None
        super().__init__(
            hub, "ncp_firmware", releases_for(hub.hass, NCP_REPOSITORY, NCP_TAG_PREFIX)
        )

    @property
    def _fw(self) -> str | None:
        ncp = self.hub.network.get("ncp")
        fw = ncp.get("fw") if isinstance(ncp, dict) else None
        return fw if isinstance(fw, str) else None

    @property
    def _runs_zrhp(self) -> bool:
        if self._backend is not None:
            return self._backend == "zrhp"
        return self._fw is not None and not self._fw.startswith("EmberZNet")

    @property
    def _offered(self) -> str | None:
        """The version of the release's image for this radio."""
        if self._release is None or self._image is None:
            return None
        return self._image.get("version") or self._release.version

    def _apply(self) -> None:
        fw = self._fw
        ember = fw is not None and fw.startswith("EmberZNet")
        # EmberZNet: `7.4.5.0` of `EmberZNet 7.4.5.0 build 397`; the
        # zigbee-rs NCP's own version keeps a pre-release suffix.
        installed = version_of(fw, pre_release=not ember) or fw
        self._attr_installed_version = installed
        if ember:
            self._attr_title = "EmberZNet"
        elif self._runs_zrhp:
            self._attr_title = "zigbee-rs NCP"
        else:
            self._attr_title = None
        rel = self._release
        offered = self._offered if self._runs_zrhp else None
        self._attr_latest_version = offered or installed
        self._attr_release_url = rel.url if rel is not None else None
        summary = self._note
        if summary is None and rel is not None:
            if self._image is None:
                summary = (
                    f"{rel.tag} has no zigbee-rs NCP image for this radio: install "
                    "an image with the zigbee_rs_hub.ncp_update action"
                )
            elif not self._runs_zrhp:
                summary = (
                    f"The radio runs {fw or 'another firmware'}: switching to the zigbee-rs NCP "
                    "is not an update, use the zigbee_rs_hub.ncp_update action"
                )
            else:
                summary = self._with_signature(f"{rel.name}: {self._image['name']}")
        self._attr_release_summary = summary

    async def _refresh(self, force: bool) -> None:
        self._note = None
        try:
            status = await self.hub.async_request("ncp/update/status")
        except HomeAssistantError:
            status = None
        backend = (status or {}).get("backend") if isinstance(status, dict) else None
        self._backend = backend.get("running") if isinstance(backend, dict) else None
        chip = status.get("chip") if isinstance(status, dict) else None
        rel = await self.releases.latest(force)
        self._release = rel
        self._image = None
        if rel is None:
            self._note = f"No {NCP_TAG_PREFIX}* release of {NCP_REPOSITORY}"
            return
        if not await self._check_signature(rel):
            return
        manifest = await self.releases.manifest(rel)
        self._image = (
            pick_h2_image(manifest, h2_release_board(status))
            if chip == H2_CHIP
            else pick_ncp_image(manifest)
        )
        installed = (
            (version_of(self._fw, pre_release=True) or self._fw) if self._runs_zrhp else None
        )
        if self._image is not None and (
            note := no_older(self.hub.url, rel, self._offered, installed)
        ):
            self._note = note
            self._image = None

    async def async_install(self, version: str | None, backup: bool, **kwargs: Any) -> None:
        """Download and check the release's GBL; the hub flashes it."""
        rel, image, offered = self._release, self._image, self._offered
        if rel is None or image is None or offered is None or not self._runs_zrhp:
            raise HomeAssistantError(
                self._attr_release_summary or "no NCP image to install: check for updates first"
            )
        if version is not None and version != offered:
            raise HomeAssistantError(f"only the newest release ({offered}) can be installed")
        data = await self.releases.fetch(
            rel, image["name"], NCP_IMAGE_MAX, image.get("sha256"), self._verified
        )
        if isinstance(image.get("size"), int) and len(data) != image["size"]:
            raise HomeAssistantError(
                f"{image['name']}: {len(data)} B, the manifest says {image['size']}"
            )
        statement = await self.releases.statement(
            rel, image["board"], image["role"], image["name"], image.get("sha256")
        )
        parts = []
        for p in image.get("parts") or []:
            pdata = await self.releases.fetch(
                rel, p["name"], NCP_IMAGE_MAX, p.get("sha256"), self._verified
            )
            if isinstance(p.get("size"), int) and len(pdata) != p["size"]:
                raise HomeAssistantError(
                    f"{p['name']}: {len(pdata)} B, the manifest says {p['size']}"
                )
            pstatement = await self.releases.statement(
                rel, image["board"], p["role"], p["name"], p.get("sha256")
            )
            parts.append((p["role"], pdata, pstatement))
        self._begin_install()
        try:
            await async_ncp_flash(
                self.hub, data, progress=self._progress, release=statement, parts=parts
            )
        finally:
            self._attr_in_progress = False
            self._attr_update_percentage = None
            await self.async_refresh()


def firmware_entities(hub: ZigbeeRsHub, added: set[str]) -> list[UpdateEntity]:
    """The firmware entities this hub supports (`maintenance` in hub/info), not in `added`.

    The hub's own also when it answered `firmware/status` while hub/info listed no
    `maintenance` yet (`hub.firmware_api`: hub 0.6.0 lists none until its NCP session is up).
    """
    maintenance = hub.info.get("maintenance")
    maintenance = maintenance if isinstance(maintenance, list) else []
    entities: list[UpdateEntity] = []
    for feature, cls in (("firmware", HubFirmwareUpdate), ("ncp_update", NcpFirmwareUpdate)):
        listed = feature in maintenance or (feature == "firmware" and hub.firmware_api)
        if listed and feature not in added:
            added.add(feature)
            entities.append(cls(hub))
    return entities


# The `ncp_update` service.

NCP_UPDATE_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
            vol.Exclusive("url", "image"): cv.url,
            vol.Exclusive("path", "image"): cv.string,
            vol.Optional("sha256"): vol.All(cv.string, vol.Match(r"^[0-9a-fA-F]{64}$")),
            vol.Optional("confirm", default=False): cv.boolean,
            vol.Optional("foreign", default=False): cv.boolean,
            vol.Optional("force", default=False): cv.boolean,
            vol.Optional("restore", default=True): cv.boolean,
            vol.Optional("upload_only", default=False): cv.boolean,
        }
    ),
    cv.has_at_least_one_key("url", "path"),
)


def _read_bytes(path: str, size_max: int) -> bytes:
    with open(path, "rb") as f:
        data = f.read(size_max + 1)
    if len(data) > size_max:
        raise ValueError(f"more than {size_max} B")
    return data


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """`ncp_update` (administrators)."""

    async def ncp_update(call: ServiceCall) -> ServiceResponse:
        hub = hub_of_call(hass, call)
        data = call.data
        if "ncp_update" not in (hub.info.get("maintenance") or []):
            raise ServiceValidationError(
                f"{hub.entry.title} has no NCP updater (only the SONOFF Dongle Max's MG24 has one)"
            )
        if not data["upload_only"] and not data["confirm"]:
            raise ServiceValidationError(
                "Flashing replaces the radio's firmware: the hub backs up the network, flashes, "
                "restarts on the new firmware and restores the network onto it. Set confirm "
                "(or upload_only to check the image first)."
            )
        if "url" in data:
            image = await download(async_get_clientsession(hass), data["url"], NCP_IMAGE_MAX)
        else:
            path = data["path"]
            if not hass.config.is_allowed_path(path):
                raise ServiceValidationError(
                    f"{path} is outside the directories Home Assistant may read (allowlist_external_dirs)"
                )
            try:
                image = await hass.async_add_executor_job(_read_bytes, path, NCP_IMAGE_MAX)
            except (OSError, ValueError) as err:
                raise ServiceValidationError(f"cannot read {path}: {err}") from err
        digest = hashlib.sha256(image).hexdigest()
        if (want := data.get("sha256")) and want.lower() != digest:
            raise ServiceValidationError(f"the image's SHA-256 is {digest}, not {want}")
        result = await async_ncp_flash(
            hub,
            image,
            foreign=data["foreign"],
            force=data["force"],
            restore=data["restore"],
            upload_only=data["upload_only"],
        )
        return {**result, "sha256": digest, "size": len(image)}

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_NCP_UPDATE,
        ncp_update,
        NCP_UPDATE_SCHEMA,
        SupportsResponse.OPTIONAL,
    )
