#!/usr/bin/env python3
"""Vendor the hub's API schema and recorded session for the compatibility tests.

The tests (tests/test_api_compat.py) replay a zigbee-rs-hub's recorded
client session (`api/golden/session.jsonl`) through the integration and
validate every frame against the hub's WebSocket API schema
(`api/schema/zrh-api-1.schema.json`, zigbee-rs-hub docs/api.md). They read
copies in tests/fixtures/hub_api/<name>/, pinned to a hub commit, so the
tests need no network and no Rust toolchain:

    tools/update_hub_fixtures.py --name main --ref main
    tools/update_hub_fixtures.py --name release --ref hub-v0.8.0

A release tag made before the schema existed has neither file: `--from-ref`
names the commit to take them from instead (the schema of the release,
`api/schema/released/<tag>.schema.json`, and a session the hub verified to
be the release's; SOURCE.json records both refs). `--hub-repo PATH` reads a
local checkout instead of GitHub. Standard library only.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures" / "hub_api"
REPO = "faronov/zigbee-rs-hub"
SCHEMA = "api/schema/zrh-api-1.schema.json"
SESSION = "api/golden/session.jsonl"


def resolve(ref: str, hub_repo: Path | None) -> str:
    """The commit SHA of `ref`."""
    if hub_repo is not None:
        out = subprocess.run(
            ["git", "-C", str(hub_repo), "rev-parse", f"{ref}^{{commit}}"],
            check=True,
            capture_output=True,
            text=True,
        )
        return out.stdout.strip()
    with urllib.request.urlopen(
        f"https://api.github.com/repos/{REPO}/commits/{ref}", timeout=30
    ) as r:
        return json.load(r)["sha"]


def fetch(sha: str, path: str, hub_repo: Path | None) -> bytes | None:
    """`path` at commit `sha`; None when it is not there."""
    if hub_repo is not None:
        out = subprocess.run(
            ["git", "-C", str(hub_repo), "show", f"{sha}:{path}"], capture_output=True, check=False
        )
        return out.stdout if out.returncode == 0 else None
    try:
        with urllib.request.urlopen(
            f"https://raw.githubusercontent.com/{REPO}/{sha}/{path}", timeout=30
        ) as r:
            return r.read()
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return None
        raise


def main(argv: list[str] | None = None) -> int:
    """Write tests/fixtures/hub_api/<name>/."""
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--name", required=True, help="fixture set: release, main")
    ap.add_argument("--ref", required=True, help="hub tag, branch or SHA")
    ap.add_argument("--from-ref", help="take the files from this ref when --ref predates them")
    ap.add_argument(
        "--hub-repo", type=Path, help="a local zigbee-rs-hub checkout instead of GitHub"
    )
    a = ap.parse_args(argv)
    sha = resolve(a.ref, a.hub_repo)
    schema, session = fetch(sha, SCHEMA, a.hub_repo), fetch(sha, SESSION, a.hub_repo)
    source = {"ref": a.ref, "sha": sha, "schema": SCHEMA, "session": SESSION}
    if schema is None or session is None:
        if not a.from_ref:
            print(f"{a.ref} has no {SCHEMA} or {SESSION}: name --from-ref", file=sys.stderr)
            return 1
        from_sha = resolve(a.from_ref, a.hub_repo)
        released = f"api/schema/released/{a.ref}.schema.json"
        schema = fetch(from_sha, released, a.hub_repo)
        session = fetch(from_sha, SESSION, a.hub_repo)
        if schema is None or session is None:
            print(f"{a.from_ref} has no {released} or {SESSION}", file=sys.stderr)
            return 1
        source.update({"from_ref": a.from_ref, "from_sha": from_sha, "schema": released})
    out = FIXTURES / a.name
    out.mkdir(parents=True, exist_ok=True)
    (out / "zrh-api-1.schema.json").write_bytes(schema)
    (out / "session.jsonl").write_bytes(session)
    (out / "SOURCE.json").write_text(json.dumps(source, indent=2) + "\n")
    version = json.loads(schema)["x-api-version"]
    print(f"{out.relative_to(ROOT)}: API {version}, {a.ref} ({sha[:12]})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
