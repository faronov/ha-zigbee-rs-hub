"""Fix flows of the hub's repair issues (monitor.py creates and clears them)."""

from __future__ import annotations

import contextlib
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from homeassistant.components.http.auth import async_sign_path
from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .const import DOMAIN
from .crash import COREDUMP_URL, ISSUE_CRASH_REPORT, github_url
from .monitor import (
    ISSUE_CATALOG_FAILED,
    ISSUE_INTERVIEW_PARTIAL,
    ISSUE_REMOVAL_FAILED,
    ISSUE_REMOVAL_PENDING,
)
from .owners import ISSUE_TWO_HUBS, async_owners

if TYPE_CHECKING:
    # Home Assistant has it from 2026.6 on.
    from homeassistant.components.repairs import RepairsFlowResult

    from .hub import ZigbeeRsHub

REINTERVIEW_TIMEOUT = 60.0
# How long the core dump's download link works.
DOWNLOAD_LINK_VALID = timedelta(hours=1)


def _hub(hass: HomeAssistant, entry_id: object) -> ZigbeeRsHub | None:
    entry = hass.config_entries.async_get_entry(str(entry_id)) if entry_id else None
    if entry is None or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED:
        return None
    return entry.runtime_data


class _HubActionFlow(RepairsFlow):
    """Confirm, then one request to the hub; its error is shown on the form."""

    def __init__(self, data: dict[str, str | int | float | None]) -> None:
        """Flow for the issue's data (`entry_id`, `device`)."""
        self._data = data

    async def async_step_init(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """The first step."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Show the issue's text; on submit run the action."""
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, self.issue_id)
        placeholders = dict(issue.translation_placeholders or {}) if issue else {}
        errors: dict[str, str] = {}
        if user_input is not None:
            hub = _hub(self.hass, self._data.get("entry_id"))
            if hub is None or not hub.connected:
                errors["base"] = "not_connected"
            else:
                try:
                    await self._run(hub)
                except HomeAssistantError as err:
                    errors["base"] = "failed"
                    placeholders["error"] = str(err)
                else:
                    return self.async_create_entry(data={})
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def _run(self, hub: ZigbeeRsHub) -> None:
        raise NotImplementedError


class ReinterviewFlow(_HubActionFlow):
    """An interview stayed partial: re-interview the device (wake it first)."""

    async def _run(self, hub: ZigbeeRsHub) -> None:
        device = str(self._data.get("device"))
        await hub.async_request("devices/reinterview", timeout=REINTERVIEW_TIMEOUT, device=device)
        hub.monitor.restarted_interview(device)


class CatalogRetryFlow(_HubActionFlow):
    """The catalog update failed: run it again."""

    async def _run(self, hub: ZigbeeRsHub) -> None:
        await hub.catalog.async_update()


class RemovalFlow(RepairsFlow):
    """A removal waits for its sleeping device or failed: force it, or keep the device."""

    def __init__(self, data: dict[str, str | int | float | None]) -> None:
        """Flow for the issue's data (`entry_id`, `device`)."""
        self._data = data

    def _placeholders(self) -> dict[str, str]:
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, self.issue_id)
        return dict(issue.translation_placeholders or {}) if issue else {}

    async def async_step_init(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """Force the removal, or keep the device."""
        return self.async_show_menu(
            step_id="init",
            menu_options=["force", "keep"],
            description_placeholders=self._placeholders(),
        )

    async def async_step_force(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """The hub forgets the device at once (`force`), HA too."""
        return await self._confirm("force", user_input, force=True)

    async def async_step_keep(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """The removal ends (`cancel`), the device stays."""
        return await self._confirm("keep", user_input, cancel=True)

    async def _confirm(
        self, step_id: str, user_input: dict[str, str] | None, **params: bool
    ) -> RepairsFlowResult:
        placeholders = self._placeholders()
        errors: dict[str, str] = {}
        if user_input is not None:
            hub = _hub(self.hass, self._data.get("entry_id"))
            if hub is None or not hub.connected:
                errors["base"] = "not_connected"
            else:
                try:
                    await hub.async_remove_request(str(self._data.get("device")), **params)
                except HomeAssistantError as err:
                    errors["base"] = "failed"
                    placeholders["error"] = str(err)
                else:
                    return self.async_create_entry(data={})
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders=placeholders,
        )


class TwoHubsFlow(RepairsFlow):
    """Two hubs list the same devices: the user says which hub has them."""

    def __init__(self, data: dict[str, str | int | float | None]) -> None:
        """Flow for the issue's data (`hub_a`, `hub_b`: config entry IDs)."""
        self._hubs = (str(data.get("hub_a")), str(data.get("hub_b")))
        self._to = ""
        self._devices: list[str] = []
        # What the user was told a merge costs.
        self._told: tuple[list[str], list[str]] = ([], [])

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> RepairsFlowResult:
        """The first step (its input is the issue's ID)."""
        return await self.async_step_hubs()

    async def async_step_hubs(self, user_input: dict[str, Any] | None = None) -> RepairsFlowResult:
        """The hub, and which of the devices (all, unless some are deselected)."""
        owners = async_owners(self.hass)
        shared = owners.shared(*self._hubs)
        if not shared:
            return self.async_abort(reason="settled")
        errors: dict[str, str] = {}
        if user_input is not None:
            self._to = user_input["hub"]
            self._devices = [d for d in shared if d in user_input["devices"]]
            if not self._devices:
                errors["devices"] = "no_devices"
            elif owners.removed_by(self._to, self._devices):
                errors["hub"] = "removed_there"
            else:
                return await self.async_step_confirm()
        labels = owners.hub_labels(*self._hubs)
        likely = owners.suggestion(shared, *self._hubs)
        hub = vol.Required("hub", default=likely) if likely else vol.Required("hub")
        return self.async_show_form(
            step_id="hubs",
            data_schema=vol.Schema(
                {
                    hub: SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=e, label=n)
                                for e, n in zip(self._hubs, labels, strict=True)
                            ],
                            mode=SelectSelectorMode.LIST,
                        )
                    ),
                    vol.Required("devices", default=shared): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=d, label=owners.device_name(d))
                                for d in shared
                            ],
                            multiple=True,
                            mode=SelectSelectorMode.LIST,
                        )
                    ),
                }
            ),
            errors=errors,
            description_placeholders={
                "hub_a": labels[0],
                "hub_b": labels[1],
                "count": str(len(shared)),
            },
        )

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """What happens to the devices, and to the other hub's list."""
        return await self._confirm("confirm", user_input)

    async def async_step_confirm_merge(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """As `confirm`, when a second device entry with settings or references goes."""
        return await self._confirm("confirm_merge", user_input)

    async def _confirm(self, step_id: str, user_input: dict[str, Any] | None) -> RepairsFlowResult:
        owners = async_owners(self.hass)
        await owners.async_settled(*self._devices)
        # As it is now: a device may have moved or gone while the form was open.
        shared = owners.shared(*self._hubs)
        if not set(self._devices) <= set(shared) or owners.removed_by(self._to, self._devices):
            return await self.async_step_hubs()
        lost, references = owners.merged(self._devices)
        if user_input is not None and (lost, references) == self._told:
            await owners.async_choose(self._devices, self._to)
            if owners.shared(*self._hubs):
                return await self.async_step_hubs()  # those that were deselected
            return self.async_create_entry(data={})
        self._told = (lost, references)
        labels = owners.hub_labels(*self._hubs)
        hub = labels[self._hubs.index(self._to)]
        other = labels[1 - self._hubs.index(self._to)]
        return self.async_show_form(
            step_id="confirm_merge" if lost else step_id,
            data_schema=vol.Schema({}),
            description_placeholders={
                "hub": hub,
                "other": other,
                "count": str(len(self._devices)),
                "devices": "\n".join(f"- {owners.device_name(d)}" for d in self._devices),
                "lost": "\n".join(f"- {line}" for line in lost) or "-",
                "references": "\n".join(f"- `{e}`" for e in references) or "-",
            },
        )


class CrashReportFlow(RepairsFlow):
    """A crash the hub kept: save its report and core dump, report it, or mark it seen.

    Reporting is a link to a prefilled GitHub issue the user opens and sends.
    """

    def __init__(self, data: dict[str, str | int | float | None]) -> None:
        """Flow for the issue's data (`entry_id`, `record`)."""
        self._data = data

    @property
    def _record(self) -> int:
        return int(self._data.get("record") or 0)

    def _placeholders(self) -> dict[str, str]:
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, self.issue_id)
        return dict(issue.translation_placeholders or {}) if issue else {}

    async def async_step_init(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """Save the files, report on GitHub, or mark the crash seen."""
        return self.async_show_menu(
            step_id="init",
            menu_options=["save", "github", "ack"],
            description_placeholders=self._placeholders(),
        )

    async def async_step_save(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """The report and the core dump into /config (and a download link); back to the menu.

        The result: `save` (with the core dump and its link), `save_report`
        (the hub has no dump of this crash) or `save_failed`.
        """
        if user_input is not None:
            return await self.async_step_init()
        placeholders = self._placeholders()
        errors: dict[str, str] = {}
        hub = _hub(self.hass, self._data.get("entry_id"))
        step = "save_failed"
        if hub is None or not hub.connected:
            errors["base"] = "not_connected"
        else:
            try:
                saved = await hub.crashes.async_save(self._record)
            except HomeAssistantError as err:
                errors["base"] = "failed"
                placeholders["error"] = str(err)
            else:
                placeholders["report_file"] = saved["report"] or "-"
                step = "save_report"
                if saved["coredump"]:
                    step = "save"
                    placeholders["coredump_file"] = saved["coredump"]
                    path = COREDUMP_URL.format(entry_id=hub.entry.entry_id, record=self._record)
                    placeholders["download"] = async_sign_path(self.hass, path, DOWNLOAD_LINK_VALID)
        return self.async_show_form(
            step_id=step,
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_save_report(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Saved without a core dump: back to the menu."""
        return await self.async_step_init()

    async def async_step_save_failed(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Not saved: back to the menu."""
        return await self.async_step_init()

    async def async_step_github(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """A link to a new issue with the report: nothing leaves without the user."""
        if user_input is not None:
            return await self.async_step_init()
        placeholders = self._placeholders()
        errors: dict[str, str] = {}
        hub = _hub(self.hass, self._data.get("entry_id"))
        record = hub.crashes.records.get(self._record) if hub is not None else None
        if hub is not None and hub.connected:
            # With its log lines, when the hub answers.
            with contextlib.suppress(HomeAssistantError):
                record = await hub.crashes.async_record(self._record)
        if record is None:
            errors["base"] = "not_connected"
            placeholders["url"] = "-"
        else:
            placeholders["url"] = github_url(record)
        return self.async_show_form(
            step_id="github",
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_ack(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """Mark the crash seen on the hub (`hub/crash/ack`): the issue goes."""
        placeholders = self._placeholders()
        errors: dict[str, str] = {}
        if user_input is not None:
            hub = _hub(self.hass, self._data.get("entry_id"))
            if hub is None or not hub.connected:
                errors["base"] = "not_connected"
            else:
                try:
                    await hub.crashes.async_ack(self._record)
                except HomeAssistantError as err:
                    errors["base"] = "failed"
                    placeholders["error"] = str(err)
                else:
                    return self.async_create_entry(data={})
        return self.async_show_form(
            step_id="ack",
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders=placeholders,
        )


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, str | int | float | None] | None
) -> RepairsFlow:
    """The fix flow of a fixable issue."""
    data = data or {}
    if issue_id.startswith(f"{ISSUE_INTERVIEW_PARTIAL}_"):
        return ReinterviewFlow(data)
    if issue_id.startswith(f"{ISSUE_CATALOG_FAILED}_"):
        return CatalogRetryFlow(data)
    if issue_id.startswith((f"{ISSUE_REMOVAL_PENDING}_", f"{ISSUE_REMOVAL_FAILED}_")):
        return RemovalFlow(data)
    if issue_id.startswith(f"{ISSUE_TWO_HUBS}_"):
        return TwoHubsFlow(data)
    if issue_id.startswith(f"{ISSUE_CRASH_REPORT}_"):
        return CrashReportFlow(data)
    return ConfirmRepairFlow()
