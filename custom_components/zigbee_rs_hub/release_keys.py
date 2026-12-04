"""The release keys this integration checks hub and NCP releases with.

Raw Ed25519 public keys (64 hex digits): the current key first, the next
one (kept offline for a rotation) second. They are the keys of
faronov/zigbee-rs-hub `keys/release-manifest-ed25519.pub.pem` and
`-2.pub.pem` (`tools/sign-manifest.py --pubkey-hex --pubkey <file>`);
the design and the maintainer's checklist are in its
docs/release-signing.md.

Empty until the maintainer creates the keys: releases are then
`unchecked` (offered, with a note that nothing was checked). With keys a
release must carry a signature one of them verifies, or it is not offered.
"""

from __future__ import annotations

RELEASE_KEYS: tuple[str, ...] = ()
