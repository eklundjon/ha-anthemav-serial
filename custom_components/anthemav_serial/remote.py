from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterable
from typing import Any

from homeassistant.components.remote import (
    ATTR_DELAY_SECS,
    ATTR_NUM_REPEATS,
    DEFAULT_DELAY_SECS,
    RemoteEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .client import AnthemClient
from .const import (
    CONF_ID,
    DOMAIN,
    FOLLOW_MAIN_KEY,
    MAIN_STEP_COMMANDS,
    MENU_KEYS,
    MENU_ZONES,
    SELECTABLE_SOURCES,
    VIDEO_MENU_KEYS,
    ZONE_2,
    ZONE_3,
    ZONE_MAIN,
    ZONE_OFF_TEXT,
    cmd_menu_key,
    cmd_power,
    cmd_show_status,
    cmd_sleep_timer,
    cmd_tone_controls,
    cmd_volume_down,
    cmd_volume_up,
    connection_signal,
    message_signal,
)
from .device import zone_device_info
from .entity import AnthemEntity
from .runtime import AnthemConfigEntry

# Sleep-timer remote commands -> P{z}Z key (0=Off, 1=30, 2=60, 3=90 min).
_SLEEP_COMMANDS = {"sleep_off": "0", "sleep_30": "1", "sleep_60": "2", "sleep_90": "3"}

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AnthemConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    client = entry.runtime_data.client
    async_add_entities(
        AnthemRemoteEntity(client, zone, entry)
        for zone in (ZONE_MAIN, ZONE_2, ZONE_3)
    )


def _resolve_command(zone: int, cmd: str) -> str | None:
    """Map a named remote command to a device command string.

    Supported commands:
      volume_up / volume_down   — one step; repeat via num_repeats
      mute_toggle
      source_seek_up / source_seek_down
      power_on / power_off
      source_{key}              — e.g. source_0 (CD), source_5 (DVD1)
      bypass / enable           — tone controls: bypass (defeat) or enable
      sleep_off / sleep_30 / sleep_60 / sleep_90  — sleep timer (minutes)
      status                    — show the zone's status on the front panel
      menu / exit / up / down / left / right / select / back / digit_0..9
                                — setup-menu navigation (Main and Zone 2)
      mode_up / mode_down / thx_up / thx_down — MODE / THX + arrow (Main)
      video_menu / video_exit / video_up / ... / video_select / video_back
                                — the video processor's menu (Main)
      follow_main               — COPY: Zone 2/3 play what Main plays
    """
    if cmd in MAIN_STEP_COMMANDS:
        return MAIN_STEP_COMMANDS[cmd] if zone == ZONE_MAIN else None
    if cmd in VIDEO_MENU_KEYS:
        return f"P1G{VIDEO_MENU_KEYS[cmd]}" if zone == ZONE_MAIN else None
    if cmd == "follow_main":
        return f"P{zone}S{FOLLOW_MAIN_KEY}" if zone != ZONE_MAIN else None
    if cmd == "status":
        return cmd_show_status(zone)
    if cmd in MENU_KEYS:
        return cmd_menu_key(zone, MENU_KEYS[cmd]) if zone in MENU_ZONES else None
    if cmd == "volume_up":
        return cmd_volume_up(zone)
    if cmd == "volume_down":
        return cmd_volume_down(zone)
    if cmd == "bypass":
        return cmd_tone_controls(zone, False)  # tone controls bypassed (defeat)
    if cmd == "enable":
        return cmd_tone_controls(zone, True)  # tone controls enabled (normal)
    if cmd in _SLEEP_COMMANDS:
        return cmd_sleep_timer(zone, _SLEEP_COMMANDS[cmd])
    if cmd == "mute_toggle":
        return f"P{zone}MT"
    if cmd == "source_seek_up":
        return f"P{zone}SS+"
    if cmd == "source_seek_down":
        return f"P{zone}SS-"
    if cmd == "power_on":
        return f"P{zone}P1"
    if cmd == "power_off":
        return f"P{zone}P0"
    if cmd.startswith("source_"):
        key = cmd[len("source_"):]
        if key in SELECTABLE_SOURCES:  # not the "c" (current source) meta key
            return f"P{zone}S{key}"
    return None


class AnthemRemoteEntity(AnthemEntity, RemoteEntity):
    """Remote entity for one Anthem zone — a send_command surface for custom
    remote cards/automations, whose on/off reflects the zone's real power.

    The toggle tracks zone power from the device stream (P{z}P{0|1}, plus the
    zone-off and unit-off text) rather than being a hardcoded "on", so it stays
    in sync with the media_player. The remote itself is not marked unavailable
    when the zone is off — commands (e.g. power_on) are still valid then.

    Disabled by default: it duplicates the media_player's power toggle on the
    zone device, so it's opt-in for custom-card / send_command use.
    """

    _attr_entity_registry_enabled_default = False

    def __init__(self, client: AnthemClient, zone: int, entry: ConfigEntry) -> None:
        self._client = client
        self.zone = zone
        self._entry_id = entry.entry_id
        device_id = entry.data[CONF_ID]
        self._attr_name = None  # the zone IS its sub-device
        self._attr_unique_id = f"{device_id}_zone{zone}_remote"
        self._attr_is_on: bool | None = None  # until the device reports power
        self._re_power = re.compile(rf"^P{zone}P([01])$")
        self._off_text = ZONE_OFF_TEXT[zone]
        self._attr_device_info = zone_device_info(entry, zone)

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
        self._client.request_query(f"P{self.zone}P?")

    @callback
    def _handle_connection(self, connected: bool) -> None:
        self._attr_available = connected
        self.async_write_ha_state()
        if connected:
            self._client.request_query(f"P{self.zone}P?")

    @callback
    def _handle_message(self, message: str) -> None:
        if m := self._re_power.match(message):
            is_on = m.group(1) == "1"
        elif message in (self._off_text, "Unit Off"):
            is_on = False
        else:
            return
        if is_on != self._attr_is_on:
            self._attr_is_on = is_on
            self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_send(cmd_power(self.zone, True))
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_send(cmd_power(self.zone, False))
        self._attr_is_on = False
        self.async_write_ha_state()

    async def async_send_command(self, command: Iterable[str], **kwargs: Any) -> None:
        num_repeats: int = kwargs.get(ATTR_NUM_REPEATS, 1)
        delay_secs: float = kwargs.get(ATTR_DELAY_SECS, DEFAULT_DELAY_SECS)

        commands = list(command)
        sends: list[str] = []
        for cmd in commands:
            device_cmd = _resolve_command(self.zone, cmd)
            if device_cmd is None:
                # Checked for every command before any is sent.
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="unknown_remote_command",
                    translation_placeholders={"command": cmd},
                )
            sends += [device_cmd] * num_repeats
        # The delay goes between sends (it's what keeps a burst from
        # overflowing the device's 64-byte buffer), not after the last one.
        for i, device_cmd in enumerate(sends):
            if i and delay_secs:
                await asyncio.sleep(delay_secs)
            await self._async_send(device_cmd)
        if "follow_main" in commands:
            # P{z}SM isn't echoed (checked on an AVM 50v), so ask.
            self._client.request_query(f"P{self.zone}S?")
