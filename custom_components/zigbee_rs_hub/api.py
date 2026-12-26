"""WebSocket JSON API client of the zigbee-rs hub (device-support spec 14).

One connection: `auth_required` → `auth` → `auth_ok`, then requests with
client-chosen ids answered by `result` frames, and `event` frames for
subscriptions (the first one is the snapshot). Without the token, the hub's
link button gives it (`async_link`, API 1.12).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import json
import logging
from typing import Any

import aiohttp

from .const import KEEPALIVE, MAX_MESSAGE, REQUEST_TIMEOUT

_LOGGER = logging.getLogger(__name__)

type EventCallback = Callable[[dict[str, Any], int], None]

# Hub API majors this integration speaks. `api_version` is `major.minor`;
# minors only add fields and messages (device-support 14.1), a new major may
# change or drop them: it is never taken for a later minor.
SUPPORTED_API_MAJORS = frozenset({1})

# What an API minor added that has no field of its own to test, by the
# version that added it. Everything else is feature-tested (the key in
# `hub/info`, the request answering `unsupported`).
API_NETWORK = (1, 1)  # network/info, the `network` topic
API_MAINTENANCE = (1, 2)  # hub/info `maintenance` once the NCP session is up
API_NETWORK_LOG = (1, 4)  # `network/events`, `device_network`
API_BACKUP_SUMMARY = (1, 4)  # a failed restore answers `previous_backup`
API_REMOVAL_WAIT = (1, 6)  # devices/remove waits for the device
API_STORE_ANNOUNCED = (1, 11)  # hub/system `store.state` is what `store` events announced
API_ALARM = (1, 16)  # alarm/* and the `alarm_panel` event (zrh-gw03 answers `unsupported`)
API_LINK_KEY_ROOM = (1, 19)  # a restore asks for `confirm_fewer_keys`


def parse_api_version(version: Any) -> tuple[int, int] | None:
    """`(major, minor)` of an `api_version`; `None` when it is not `major.minor` numbers."""
    parts = str(version).split(".")
    if len(parts) < 2 or not all(p.isdigit() for p in parts[:2]):
        return None
    return int(parts[0]), int(parts[1])


def api_supported(version: Any) -> bool:
    """Whether this integration speaks the hub's API: its major is a supported one.

    A hub that names no version (before `api_version` existed) speaks 1.0.
    """
    if version is None:
        return True
    parsed = parse_api_version(version)
    return parsed is not None and parsed[0] in SUPPORTED_API_MAJORS


def api_has(version: Any, since: tuple[int, int]) -> bool:
    """Whether a hub of API `version` has what API `since` added: the same major, at least that minor."""
    parsed = (1, 0) if version is None else parse_api_version(version)
    return parsed is not None and parsed[0] == since[0] and parsed[1] >= since[1]


class HubError(Exception):
    """Base error."""


class CannotConnect(HubError):
    """The hub cannot be reached or closed the connection."""


class InvalidAuth(HubError):
    """The hub refused the token."""


class UnsupportedApi(HubError):
    """The hub speaks an API major this integration does not."""

    def __init__(self, version: Any) -> None:
        """Error for the hub's `api_version`."""
        self.version = str(version)
        self.supported = ", ".join(f"{m}.x" for m in sorted(SUPPORTED_API_MAJORS))
        super().__init__(f"the hub speaks API {self.version}, this integration {self.supported}")


class LinkError(HubError):
    """The hub's link button gave no token.

    `code` is the hub's (`unsupported`: no button, also a hub before API
    1.12; `forbidden`: not from the hub's subnet; `timeout`: nobody held
    the button in time; `busy`, `conflict`: another client asked too).
    """

    def __init__(self, code: str, message: str = "") -> None:
        """Error with the hub's code and message."""
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message


class HubApiError(HubError):
    """A request failed on the hub (`success: false`)."""

    def __init__(
        self,
        code: str,
        message: str,
        backup: dict[str, Any] | None = None,
        previous_backup: dict[str, Any] | None = None,
        reason: str | None = None,
        hint: str | None = None,
    ) -> None:
        """Error with the hub's code and message, and what to do (`hint`)."""
        text = f"{code}: {message}" if message else code
        # API 1.15: `reason` (a word) and `hint` (what the user can do, e.g.
        # `network_not_up`: "create one: Create network on the Network card").
        super().__init__(f"{text} ({hint})" if hint else text)
        self.code = code
        self.message = message
        self.reason = reason
        self.hint = hint
        # A restore or reset that failed after the leave answers the replaced
        # network's backup next to the error (device-support 14.6): the file
        # up to hub 0.4.1 (`backup`), a summary without keys since API 1.4
        # (`previous_backup`, with `kept`: the request that returns the file).
        self.backup = backup
        self.previous_backup = previous_backup


def hub_url(host: str, port: int, path: str) -> str:
    """WebSocket URL of the API."""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if not path.startswith("/"):
        path = "/" + path
    return f"ws://{host}:{port}{path}"


async def _read_frame(ws: aiohttp.ClientWebSocketResponse) -> dict[str, Any]:
    """The next text frame, as an object; raises `CannotConnect`."""
    msg = await ws.receive()
    if msg.type in (
        aiohttp.WSMsgType.CLOSE,
        aiohttp.WSMsgType.CLOSED,
        aiohttp.WSMsgType.CLOSING,
    ):
        raise CannotConnect("connection closed")
    if msg.type == aiohttp.WSMsgType.ERROR:
        raise CannotConnect(str(ws.exception()))
    if msg.type != aiohttp.WSMsgType.TEXT:
        raise CannotConnect(f"unexpected frame type {msg.type}")
    try:
        data = json.loads(msg.data)
    except ValueError as err:
        raise CannotConnect(f"invalid JSON: {err}") from err
    if not isinstance(data, dict):
        raise CannotConnect("frame is not an object")
    return data


# How much longer than the hub's window the link waits for its answer.
LINK_SLACK = 10.0


async def async_link(
    session: aiohttp.ClientSession,
    url: str,
    on_waiting: Callable[[dict[str, Any]], None] | None = None,
) -> str:
    """The API token from the hub's link button (`hub/link/start`, API 1.12).

    Asks before `auth`, then waits until someone holds the hub's button
    (the hub's `window_s`). `on_waiting` gets the hub's `link` (`press`:
    how, `window_s`) with `left_s` once the hub waits for this request.
    Raises `LinkError` (`unsupported` when the hub announces no button) or
    `CannotConnect`.
    """
    try:
        ws = await session.ws_connect(
            url,
            timeout=aiohttp.ClientWSTimeout(ws_close=REQUEST_TIMEOUT),
            max_msg_size=MAX_MESSAGE,
        )
    except (aiohttp.ClientError, TimeoutError, OSError) as err:
        raise CannotConnect(str(err)) from err
    try:
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                first = await _read_frame(ws)
        except TimeoutError as err:
            raise CannotConnect("no auth_required") from err
        if first.get("type") != "auth_required":
            raise CannotConnect(f"unexpected first frame {first.get('type')}")
        link = first.get("link")
        if not isinstance(link, dict):
            raise LinkError("unsupported", "the hub has no link button")
        window = link.get("window_s")
        window = float(window) if isinstance(window, int | float) and window > 0 else 60.0
        await ws.send_str(json.dumps({"id": 1, "type": "hub/link/start"}))
        async with asyncio.timeout(window + LINK_SLACK):
            while True:
                frame = await _read_frame(ws)
                if frame.get("type") == "link_waiting" and frame.get("id") == 1:
                    if on_waiting is not None:
                        on_waiting({**link, "left_s": frame.get("left_s")})
                    continue
                if frame.get("type") != "result" or frame.get("id") != 1:
                    continue
                if frame.get("success"):
                    token = (frame.get("result") or {}).get("token")
                    if isinstance(token, str) and token:
                        return token
                    raise CannotConnect("the hub granted no token")
                error = frame.get("error") or {}
                raise LinkError(
                    str(error.get("code") or "unknown"), str(error.get("message") or "")
                )
    except TimeoutError as err:
        raise LinkError("timeout", "the hub did not answer within its window") from err
    finally:
        with contextlib.suppress(Exception):
            await ws.close()


class HubClient:
    """One authenticated WebSocket connection."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        url: str,
        token: str,
        on_close: Callable[[], None] | None = None,
    ) -> None:
        """Client for `url`; `on_close` runs once the connection is gone."""
        self._session = session
        self.url = url
        self._token = token
        self._on_close = on_close
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._reader: asyncio.Task[None] | None = None
        self._keepalive: asyncio.Task[None] | None = None
        self._keepalive_closing = False
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._subscriptions: dict[int, EventCallback] = {}
        # Other unsolicited messages (`ota/block_needed`).
        self.on_message: Callable[[dict[str, Any]], None] | None = None
        self.hello: dict[str, Any] = {}
        self.closed = asyncio.Event()

    @property
    def connected(self) -> bool:
        """Whether the socket is open."""
        return self._ws is not None and not self._ws.closed and not self.closed.is_set()

    async def connect(self) -> dict[str, Any]:
        """Open the socket and authenticate; returns the `auth_ok` frame."""
        try:
            self._ws = await self._session.ws_connect(
                self.url,
                timeout=aiohttp.ClientWSTimeout(ws_close=REQUEST_TIMEOUT),
                max_msg_size=MAX_MESSAGE,
            )
        except (aiohttp.ClientError, TimeoutError, OSError) as err:
            raise CannotConnect(str(err)) from err
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                first = await self._receive()
                if first.get("type") != "auth_required":
                    raise CannotConnect(f"unexpected first frame {first.get('type')}")
                await self._ws.send_str(json.dumps({"type": "auth", "token": self._token}))
                reply = await self._receive()
            if reply.get("type") == "auth_invalid":
                raise InvalidAuth(reply.get("message", "unauthorized"))
            if reply.get("type") != "auth_ok":
                raise CannotConnect(f"unexpected auth reply {reply.get('type')}")
            if not api_supported(reply.get("api_version")):
                raise UnsupportedApi(reply.get("api_version"))
        except TimeoutError as err:
            await self._abort()
            raise CannotConnect("no answer to auth") from err
        except BaseException:
            # Also on cancellation (unload during a reconnect): no open socket left.
            await self._abort()
            raise
        self.hello = reply
        self._reader = asyncio.create_task(self._read_loop(), name="zigbee_rs_hub reader")
        self._keepalive = asyncio.create_task(
            self._keepalive_loop(), name="zigbee_rs_hub keepalive"
        )
        return reply

    async def _keepalive_loop(self) -> None:
        """A request now and then: a hub that stopped answering is dropped.

        An application-level check rather than WebSocket pings, so it does
        not depend on how the hub's HTTP server treats control frames.
        """
        while self.connected:
            await asyncio.sleep(KEEPALIVE)
            try:
                await self.request("hub/info", timeout=REQUEST_TIMEOUT)
            except HubApiError as err:
                if err.code != "timeout":
                    continue  # it answered
                _LOGGER.warning("The hub at %s stopped answering", self.url)
            except CannotConnect:
                pass
            else:
                continue
            if self._ws is not None:
                # Not cancelled by `_finish` half-way through the close.
                self._keepalive_closing = True
                await self._ws.close()
            return

    async def _receive(self) -> dict[str, Any]:
        assert self._ws is not None
        return await _read_frame(self._ws)

    async def _abort(self) -> None:
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
        self.closed.set()

    async def _read_loop(self) -> None:
        assert self._ws is not None
        try:
            async for msg in self._ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    if msg.type == aiohttp.WSMsgType.ERROR:
                        err = msg.data if isinstance(msg.data, BaseException) else None
                        if (
                            isinstance(err, aiohttp.WebSocketError)
                            and err.code == aiohttp.WSCloseCode.MESSAGE_TOO_BIG
                        ):
                            _LOGGER.warning(
                                "The hub at %s sent a message over %d bytes (%s); reconnecting",
                                self.url,
                                MAX_MESSAGE,
                                err,
                            )
                        else:
                            _LOGGER.debug("WebSocket error: %s", err or self._ws.exception())
                        break
                    continue
                try:
                    frame = json.loads(msg.data)
                except ValueError:
                    _LOGGER.warning("Ignoring a frame that is not JSON: %.200s", msg.data)
                    continue
                if isinstance(frame, dict):
                    self._dispatch(frame)
            else:
                # The hub closes a client that fell behind (1013) and one
                # whose requests it has no room for: it is connected again.
                code = self._ws.close_code
                if code not in (None, aiohttp.WSCloseCode.OK, aiohttp.WSCloseCode.GOING_AWAY):
                    _LOGGER.info("The hub at %s closed the connection (%s)", self.url, code)
        except Exception:
            _LOGGER.exception("WebSocket reader failed")
        finally:
            self._finish()

    def _dispatch(self, frame: dict[str, Any]) -> None:
        kind = frame.get("type")
        if kind == "result":
            fut = self._pending.pop(frame.get("id"), None)
            if fut is None or fut.done():
                return
            if frame.get("success"):
                fut.set_result(frame.get("result"))
            else:
                err = frame.get("error") or {}
                backup = frame.get("backup")
                previous = frame.get("previous_backup")
                fut.set_exception(
                    HubApiError(
                        str(err.get("code", "error")),
                        str(err.get("message", "")),
                        backup if isinstance(backup, dict) else None,
                        previous if isinstance(previous, dict) else None,
                        str(err["reason"]) if err.get("reason") else None,
                        str(err["hint"]) if err.get("hint") else None,
                    )
                )
        elif kind == "event":
            cb = self._subscriptions.get(frame.get("id"))
            event = frame.get("event")
            if cb is not None and isinstance(event, dict):
                try:
                    cb(event, int(frame.get("seq", 0)))
                except Exception:
                    _LOGGER.exception("Error handling hub event %s", event.get("topic"))
        elif self.on_message is not None:
            try:
                self.on_message(frame)
            except Exception:
                _LOGGER.exception("Error handling hub message %s", kind)

    def _finish(self) -> None:
        self.closed.set()
        if (
            self._keepalive is not None
            and self._keepalive is not asyncio.current_task()
            and not self._keepalive_closing
        ):
            self._keepalive.cancel()
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(CannotConnect("connection closed"))
        self._pending.clear()
        if self._on_close is not None:
            cb, self._on_close = self._on_close, None
            cb()

    async def close(self) -> None:
        """Close the connection (does not call `on_close`)."""
        self._on_close = None
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
        if self._reader is not None:
            self._reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader
        self._finish()
        if self._keepalive is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._keepalive

    async def request(self, req_type: str, timeout: float = REQUEST_TIMEOUT, **params: Any) -> Any:
        """Send one request and wait for its result."""
        rid = self._next_id
        self._next_id += 1
        return await self._call(rid, req_type, timeout, params)

    async def subscribe(self, topics: list[str], callback: EventCallback) -> int:
        """Subscribe; `callback` gets the snapshot, then the deltas."""
        rid = self._next_id
        self._next_id += 1
        # Registered before sending: the snapshot follows the result at once.
        self._subscriptions[rid] = callback
        try:
            await self._call(rid, "subscribe", REQUEST_TIMEOUT, {"topics": topics})
        except HubError:
            self._subscriptions.pop(rid, None)
            raise
        return rid

    async def _call(self, rid: int, req_type: str, timeout: float, params: dict[str, Any]) -> Any:
        if not self.connected or self._ws is None:
            raise CannotConnect("not connected")
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            await self._ws.send_str(json.dumps({"id": rid, "type": req_type, **params}))
            async with asyncio.timeout(timeout):
                return await fut
        except TimeoutError as err:
            raise HubApiError("timeout", f"no answer to {req_type}") from err
        except (aiohttp.ClientError, ConnectionError, RuntimeError) as err:
            raise CannotConnect(str(err)) from err
        finally:
            self._pending.pop(rid, None)
