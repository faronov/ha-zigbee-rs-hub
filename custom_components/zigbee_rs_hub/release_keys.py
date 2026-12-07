"""The release keys this integration checks hub and NCP releases with.

Raw Ed25519 public keys (64 hex digits): the current key first, the next
one (kept offline for a rotation) second. They are the keys of
faronov/zigbee-rs-hub `keys/release-manifest-ed25519.pub.pem` (key id
`9f5af66f6b888699`) and `-2.pub.pem` (key id `67bc87d9f9844409`), the same
files as faronov/zigbee-rs `keys/` (`tools/sign-manifest.py --pubkey-hex
--pubkey <file>`); the design and the maintainer's checklist are in its
docs/release-signing.md. A release must carry a signature one of them
verifies, or it is not offered; a rotation changes them here and in both
repositories at once.
"""

from __future__ import annotations

RELEASE_KEYS: tuple[str, ...] = (
    "cc7005fc5da1e02f873335f7fd11d68ad93e722a6d080442622d817a5e063de0",
    "9b28e5b2be4c0a5837cf309d9c895a5c6912a9d0cc3e106edc37b9d69d7ab4dd",
)
