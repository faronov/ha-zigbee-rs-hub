"""A hub that replays a recorded zigbee-rs-hub session (tests/test_api_compat.py).

The session (`session.jsonl`, recorded by the hub's own tests, zigbee-rs-hub
docs/api.md) holds every frame of a client session both ways. The replay
answers each request the integration sends with the frames the hub sent
after the recorded request of the same type and parameters (its `id` and
the subscription IDs rewritten), and validates every frame the integration
sends against the hub's API schema.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

FIXTURES = Path(__file__).parent / "fixtures" / "hub_api"


def fixture_sets() -> list[str]:
    """Names of the vendored fixture sets (release, main)."""
    return sorted(p.name for p in FIXTURES.iterdir() if (p / "session.jsonl").exists())


@dataclass
class Exchange:
    """A recorded request and the hub's frames up to the next request."""

    request: dict[str, Any]
    replies: list[dict[str, Any]] = field(default_factory=list)
    invalid: bool = False


class Schema:
    """The hub's API schema: frames and results validated by reference."""

    def __init__(self, path: Path) -> None:
        """Load and check the schema itself."""
        self.doc = json.loads(path.read_text())
        Draft202012Validator.check_schema(self.doc)
        self.version: str = self.doc["x-api-version"]
        resource = Resource.from_contents(self.doc)
        self._registry = Registry().with_resource(self.doc["$id"], resource)
        self._validators: dict[str, Draft202012Validator] = {}

    @property
    def defs(self) -> dict[str, Any]:
        """`$defs`."""
        return self.doc["$defs"]

    def errors(self, value: Any, *path: str) -> list[str]:
        """Why `value` does not validate against `$defs/<path>` (none: it does)."""
        pointer = "/".join(p.replace("~", "~0").replace("/", "~1") for p in path)
        v = self._validators.get(pointer)
        if v is None:
            v = Draft202012Validator(
                {"$ref": f"{self.doc['$id']}#/$defs/{pointer}"}, registry=self._registry
            )
            self._validators[pointer] = v
        return [
            f"{'/'.join(str(p) for p in e.absolute_path) or '/'}: {e.message}"
            for e in v.iter_errors(value)
        ]

    def client_errors(self, frame: dict[str, Any]) -> list[str]:
        """A frame from the client: `auth` or a request whose parameters the
        schema declares (also where it does not refuse unknown ones)."""
        if frame.get("type") == "auth":
            return self.errors(frame, "frames", "auth")
        errs = self.errors(frame, "request")
        req = self.defs["requests"].get(frame.get("type"))
        if req is not None:
            undeclared = sorted(set(frame) - set(req.get("properties", {})))
            if undeclared:
                errs.append(
                    f"{frame['type']}: parameters the schema does not declare: {undeclared}"
                )
        return errs

    def server_errors(self, frame: dict[str, Any]) -> list[str]:
        """A frame from the hub, by its type."""
        ty = frame.get("type")
        if ty == "auth" or ty not in self.defs["frames"]:
            return [f"unknown hub frame type {ty!r}"]
        return self.errors(frame, "frames", ty)


def load_session(path: Path) -> tuple[list[dict[str, Any]], list[Exchange]]:
    """The hub's frames before the first request (auth), and the exchanges."""
    hello: list[dict[str, Any]] = []
    exchanges: list[Exchange] = []
    for line in path.read_text().splitlines():
        d = json.loads(line)
        if "send" in d:
            if d["send"].get("type") == "auth":
                continue
            exchanges.append(Exchange(d["send"], invalid=bool(d.get("invalid"))))
        elif "recv" in d:
            (exchanges[-1].replies if exchanges else hello).append(d["recv"])
    return hello, exchanges


def _params(frame: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in frame.items() if k != "id"}


class ReplayHub:
    """The recorded hub on a local WebSocket (`/api`)."""

    def __init__(self, name: str) -> None:
        """Fixture set `name` (tests/fixtures/hub_api/<name>/)."""
        self.name = name
        root = FIXTURES / name
        self.schema = Schema(root / "zrh-api-1.schema.json")
        self.hello, self.exchanges = load_session(root / "session.jsonl")
        self.sent: list[dict[str, Any]] = []
        self.problems: list[str] = []
        # Requests the session has no answer for (their parameters, JSON).
        self.unrecorded: list[str] = []
        self.port = 0
        self._runner: web.AppRunner | None = None

    async def start(self) -> None:
        """Listen on 127.0.0.1."""
        app = web.Application()
        app.router.add_get("/api", self._handler)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        assert site._server is not None
        self.port = site._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        """Stop listening."""
        if self._runner is not None:
            await self._runner.cleanup()

    def find(self, frame: dict[str, Any]) -> Exchange | None:
        """The recorded exchange for a request: the same type and parameters,
        else the same type and the parameters that name what it addresses."""
        same = [e for e in self.exchanges if not e.invalid and e.request["type"] == frame["type"]]
        for e in same:
            if _params(e.request) == _params(frame):
                return e
        keys = ("device", "uid", "command", "topics", "duration_s")
        for e in same:
            if all(e.request.get(k) == frame.get(k) for k in keys):
                return e
        return None

    def _offline(self, v: Any) -> Any:
        """`v` with its URLs (an OTA index, a catalog) on this server, which
        answers 404: the tests stay off the network."""
        if isinstance(v, str) and v.startswith(("http://", "https://")):
            return f"http://127.0.0.1:{self.port}/offline"
        if isinstance(v, list):
            return [self._offline(x) for x in v]
        if isinstance(v, dict):
            return {k: self._offline(x) for k, x in v.items()}
        return v

    async def _handler(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        # The recorded subscription IDs → the client's.
        subs: dict[Any, Any] = {}
        await ws.send_str(json.dumps(self.hello[0]))
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                break
            frame = json.loads(msg.data)
            self.sent.append(frame)
            self.problems += [f"{frame.get('type')}: {e}" for e in self.schema.client_errors(frame)]
            if frame.get("type") == "auth":
                await ws.send_str(json.dumps(self.hello[1]))
                continue
            ex = self.find(frame)
            if ex is None:
                self.unrecorded.append(json.dumps(_params(frame), sort_keys=True))
                await ws.send_str(
                    json.dumps(
                        {
                            "type": "result",
                            "id": frame["id"],
                            "success": False,
                            "error": {
                                "code": "unsupported",
                                "message": "not in the recorded session",
                            },
                        }
                    )
                )
                continue
            if frame["type"] == "subscribe":
                subs[ex.request["id"]] = frame["id"]
            if frame["type"] == "unsubscribe":
                frame_sub = {v: k for k, v in subs.items()}.get(frame.get("subscription"))
                subs.pop(frame_sub, None)
            for reply in ex.replies:
                out = self._offline(reply)
                if out["type"] == "result":
                    out["id"] = frame["id"]
                elif out["type"] == "event":
                    if out["id"] not in subs:
                        continue
                    out["id"] = subs[out["id"]]
                await ws.send_str(json.dumps(out))
        return ws
