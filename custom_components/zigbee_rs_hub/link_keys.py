"""Link keys a hub's radio has no room for, in a restore or an import.

A radio keeps the link keys of a limited number of devices. Since API 1.19
the hub refuses a restore or an import that would lose some, before it
changes anything, until the call has `confirm_fewer_keys`; its answer then
names the devices without a key (`devices_without_key`). Older hubs neither
know the field nor ask.
"""

from __future__ import annotations

import re
from typing import Any

from homeassistant.exceptions import ServiceValidationError

from .api import API_LINK_KEY_ROOM, HubApiError, api_has
from .const import DOMAIN

FIELD = "confirm_fewer_keys"
_ROOM = re.compile(r"\bonly (\d+) of the backup's (\d+) devices")
# The radio does not say how many it keeps.
_UNKNOWN = re.compile(r"\bcannot find out how many link keys .* those of (\d+) devices")


def options(api_version: Any, confirmed: bool) -> dict[str, Any]:
    """The request's field, for a hub that has it."""
    return {FIELD: True} if confirmed and api_has(api_version, API_LINK_KEY_ROOM) else {}


def refusal(err: HubApiError) -> ServiceValidationError | None:
    """What the user can do when the hub asks for the field; `None` for other errors."""
    if FIELD not in err.message:
        return None
    if (unknown := _UNKNOWN.search(err.message)) is not None:
        return ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="fewer_keys_unknown",
            translation_placeholders={"total": unknown[1]},
        )
    if (found := _ROOM.search(err.message)) is None:
        return None
    kept, total = (int(n) for n in found.groups())
    # The hub says so when newer firmware of its radio keeps more keys.
    update = "update the radio first" in err.message.lower()
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="fewer_keys_update" if update else "fewer_keys",
        translation_placeholders={
            "kept": str(kept),
            "total": str(total),
            "lost": str(total - kept),
        },
    )


def notice(network: Any) -> str:
    """A sentence for an import's notification: the devices without a key."""
    left = network.get("devices_without_key") if isinstance(network, dict) else None
    if not isinstance(left, dict) or not left.get("count"):
        return ""
    devices = [d for d in left.get("devices") or [] if isinstance(d, dict)]
    names = ", ".join(str(d.get("name") or d.get("id")) for d in devices)
    more = ", …" if left["count"] > len(devices) else ""
    return (
        f"The radio had no room for the link keys of {left['count']} devices ({names}{more}): they "
        "keep working, but may have to be paired again when they lose the network. "
    )
