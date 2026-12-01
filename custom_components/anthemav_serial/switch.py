from __future__ import annotations

import logging
import re
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .client import AnthemClient
from .const import (
    CONF_ID,
    CONF_TRIGGER_CONTROL,
    DOMAIN,
    ZONE_MAIN,
    ZONE_OFF_TEXT,
    cmd_auto_timers,
    cmd_hp_mute,
    cmd_panel_lock,
    cmd_tone_controls,
    cmd_trigger,
    connection_signal,
    message_signal,
)
from .device import (
    headphone_device_info,
    processor_device_info,
    zone_device_info,
)
from .entity import AnthemEntity
from .runtime import AnthemConfigEntry

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AnthemConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    client = entry.runtime_data.client
    # Tone control is a switch on the Main zone only (it reliably reports
    # P1TE). Zones 2/3 are usually off and don't report tone state, so a switch
    # there would sit in a misleading "unknown"/optimistic state — those zones
    # get fire-and-forget "bypass"/"enable" commands on their remote entities.
    entities: list[SwitchEntity] = [AnthemToneDefeatSwitch(client, ZONE_MAIN, entry)]
    entities.append(AnthemPanelLockSwitch(client, entry))
    entities.append(AnthemAutoTimersSwitch(client, entry))
    entities.append(AnthemHeadphoneMuteSwitch(client, entry))
    # Triggers are opt-in (options flow): enabling them takes the unit's 12V
    # triggers under RS-232 control, detaching them from their auto conditions.
    if entry.options.get(CONF_TRIGGER_CONTROL, False):
        entities += [AnthemTriggerSwitch(client, num, entry) for num in (1, 2, 3)]
    else:
        # Turned off (or never on): drop any trigger switches left from when it
        # was on, rather than leaving them in the registry as unavailable.
        registry = er.async_get(hass)
        for num in (1, 2, 3):
            unique_id = AnthemTriggerSwitch.unique_id_for(entry, num)
            if entity_id := registry.async_get_entity_id("switch", DOMAIN, unique_id):
                registry.async_remove(entity_id)
    async_add_entities(entities)


class _AnthemSwitchBase(AnthemEntity, SwitchEntity):
    """Shared wiring: device info, message subscription, initial query."""

    # True for entities that stay unavailable until the device answers their
    # query, at startup and again after a reconnect; see _handle_connection.
    _available_on_reply = False

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, client: AnthemClient, entry: ConfigEntry) -> None:
        self._client = client
        self._entry_id = entry.entry_id
        # Most switches live on the processor; zone/headphone ones override below.
        self._attr_device_info = processor_device_info(entry)
        if self._available_on_reply:
            self._attr_available = False

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, message_signal(self._entry_id), self._handle_message
            )
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, connection_signal(self._entry_id), self._handle_connection
            )
        )
        await self._request_state()

    async def _request_state(self) -> None:
        """Send the query that elicits this switch's current state (if any)."""

    @callback
    def _handle_connection(self, connected: bool) -> None:
        # Unavailable on a drop; on reconnect re-query. Entities that wait for
        # the reply don't turn available first: one that follows a zone's
        # power would otherwise flap, since an off zone answers with zone-off
        # text instead of a value.
        if not connected or not self._available_on_reply:
            self._attr_available = connected
            self.async_write_ha_state()
        if connected:
            self.hass.async_create_task(self._request_state())

    @callback
    def _handle_message(self, message: str) -> None:
        """Update state from a raw device message (overridden by subclasses)."""


class AnthemToneDefeatSwitch(_AnthemSwitchBase):
    """Main-zone tone defeat (P{z}TE). On = tone controls bypassed (defeated);
    off = normal operation (enabled) — inverted from the device flag (TE1 =
    enabled) so the switch is off in the default state.

    A powered-off zone can't report its tone state (the P{z}TE? query comes back
    as "Main Off"), so the switch is *unavailable* while the zone is off rather
    than guessing, and a true toggle once the zone is on and reports.
    """

    _available_on_reply = True

    _attr_icon = "mdi:tune-vertical"

    def __init__(self, client: AnthemClient, zone: int, entry: ConfigEntry) -> None:
        super().__init__(client, entry)
        self.zone = zone
        self._attr_device_info = zone_device_info(entry, zone)
        self._attr_translation_key = "tone_defeat"
        self._attr_unique_id = f"{entry.data[CONF_ID]}_zone{zone}_tone"
        self._attr_is_on: bool | None = None
        self._re = re.compile(rf"^P{zone}TE([01])$")
        self._power_off = frozenset({f"P{zone}P0", ZONE_OFF_TEXT[zone], "Unit Off"})
        self._power_on = f"P{zone}P1"

    async def _request_state(self) -> None:
        self._client.request_query(f"P{self.zone}TE?")

    @callback
    def _handle_message(self, message: str) -> None:
        if m := self._re.match(message):
            defeated = m.group(1) == "0"  # TE0 = bypassed = defeat on
            if defeated != self._attr_is_on or not self._attr_available:
                self._attr_is_on = defeated
                self._attr_available = True
                self.async_write_ha_state()
        elif message in self._power_off:
            if self._attr_available:
                self._attr_available = False
                self._attr_is_on = None
                self.async_write_ha_state()
        elif message == self._power_on:
            # Zone came on — re-query so the toggle reflects the real state.
            self._client.request_query(f"P{self.zone}TE?")

    async def async_turn_on(self, **kwargs: Any) -> None:
        # Defeat on -> bypass the tone controls (TE0).
        await self._async_send(cmd_tone_controls(self.zone, False))
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        # Defeat off -> normal operation, tone controls enabled (TE1).
        await self._async_send(cmd_tone_controls(self.zone, True))
        self._attr_is_on = False
        self.async_write_ha_state()


class AnthemPanelLockSwitch(_AnthemSwitchBase, RestoreEntity):
    """Front-panel lockout (FPL). Write-only, but reliably state-trackable: it
    only clears via our command or a unit/main power-off — and we observe those.
    The last state is restored across restarts; a power-off still forces it off.
    """

    _attr_icon = "mdi:lock"
    _attr_entity_registry_enabled_default = False  # rarely used

    # Front-panel lock resets to off whenever the unit/main powers off.
    _POWER_OFF = frozenset({"Unit Off", ZONE_OFF_TEXT[ZONE_MAIN], "P1P0"})

    def __init__(self, client: AnthemClient, entry: ConfigEntry) -> None:
        super().__init__(client, entry)
        self._attr_translation_key = "panel_lock"
        self._attr_unique_id = f"{entry.data[CONF_ID]}_panel_lock"
        # No query; default off, restored from last state, then tracked.
        self._attr_is_on = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None and last.state in ("on", "off"):
            self._attr_is_on = last.state == "on"

    @callback
    def _handle_message(self, message: str) -> None:
        if message in self._POWER_OFF and self._attr_is_on:
            self._attr_is_on = False
            self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_send(cmd_panel_lock(True))
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_send(cmd_panel_lock(False))
        self._attr_is_on = False
        self.async_write_ha_state()


class AnthemAutoTimersSwitch(_AnthemSwitchBase):
    """Master enable for the auto on/off timers (STE)."""

    _available_on_reply = True

    _attr_icon = "mdi:timer-cog-outline"
    _attr_entity_registry_enabled_default = False  # rarely used

    def __init__(self, client: AnthemClient, entry: ConfigEntry) -> None:
        super().__init__(client, entry)
        self._attr_translation_key = "auto_timers"
        self._attr_unique_id = f"{entry.data[CONF_ID]}_auto_timers"
        self._attr_is_on: bool | None = None
        self._re = re.compile(r"^STE([01])$")

    async def _request_state(self) -> None:
        self._client.request_query("STE?")

    @callback
    def _handle_message(self, message: str) -> None:
        if m := self._re.match(message):
            is_on = m.group(1) == "1"
            if is_on != self._attr_is_on or not self._attr_available:
                self._attr_is_on = is_on
                self._attr_available = True
                self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_send(cmd_auto_timers(True))
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_send(cmd_auto_timers(False))
        self._attr_is_on = False
        self.async_write_ha_state()


class AnthemHeadphoneMuteSwitch(_AnthemSwitchBase):
    """Headphone mute (HM). Independent of zone power, queried via H?; state
    also rides along in the combined HSuVvMw status.
    """

    _available_on_reply = True

    _attr_icon = "mdi:headphones-off"
    _attr_entity_category = None  # a primary control, not config

    def __init__(self, client: AnthemClient, entry: ConfigEntry) -> None:
        super().__init__(client, entry)
        self._attr_device_info = headphone_device_info(entry)
        self._attr_translation_key = "headphone_mute"
        self._attr_unique_id = f"{entry.data[CONF_ID]}_hp_mute"
        self._attr_is_on: bool | None = None
        self._re = re.compile(r"^HM([01])$")
        self._re_combined = re.compile(r"^HS[0-9c-j]V[+-]\d+\.\d+M([01])$")

    async def _request_state(self) -> None:
        self._client.request_query("H?")

    @callback
    def _handle_message(self, message: str) -> None:
        if m := (self._re.match(message) or self._re_combined.match(message)):
            is_on = m.group(1) == "1"
            if is_on != self._attr_is_on or not self._attr_available:
                self._attr_is_on = is_on
                self._attr_available = True
                self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_send(cmd_hp_mute(True))
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_send(cmd_hp_mute(False))
        self._attr_is_on = False
        self.async_write_ha_state()


class AnthemTriggerSwitch(_AnthemSwitchBase, RestoreEntity):
    """A 12V trigger output (t{n}T). Write-only (assumed state). Each write
    asserts RS-232 trigger mode (StE2); on main power-on the held state is
    re-applied, since the outputs come up off after a power cycle. The last
    state is restored across restarts (HA is the source of truth).
    """

    _attr_icon = "mdi:flash"
    _attr_assumed_state = True  # no device feedback for trigger state
    _attr_entity_category = None  # a real control (drives external gear), not config

    @staticmethod
    def unique_id_for(entry: ConfigEntry, num: int) -> str:
        return f"{entry.data[CONF_ID]}_trigger{num}"

    def __init__(self, client: AnthemClient, num: int, entry: ConfigEntry) -> None:
        super().__init__(client, entry)
        self.num = num
        self._attr_translation_key = "trigger"
        self._attr_translation_placeholders = {"num": str(num)}
        self._attr_unique_id = self.unique_id_for(entry, num)
        self._attr_is_on = False  # optimistic; HA is the source of truth

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None and last.state in ("on", "off"):
            self._attr_is_on = last.state == "on"

    @callback
    def _handle_message(self, message: str) -> None:
        # Re-apply on main power-on — triggers reset to off after a power cycle.
        if message == "P1P1" and self._attr_is_on:
            self._client.request_query(cmd_trigger(self.num, True))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_send(cmd_trigger(self.num, True))
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_send(cmd_trigger(self.num, False))
        self._attr_is_on = False
        self.async_write_ha_state()
