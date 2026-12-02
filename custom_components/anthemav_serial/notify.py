"""Front-panel / on-screen messages (P{z}z) for Main and Zone 2."""
from __future__ import annotations

from homeassistant.components.notify import NotifyEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .client import AnthemClient
from .const import (
    CONF_ID,
    DOMAIN,
    MESSAGE_LINE_LENGTH,
    ZONE_2,
    ZONE_MAIN,
    ZONE_OFF_TEXT,
    cmd_message,
    connection_signal,
    message_signal,
)
from .device import zone_device_info
from .entity import AnthemEntity
from .runtime import AnthemConfigEntry

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AnthemConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    client = entry.runtime_data.client
    # Zone 3 has no on-screen display and no P3z.
    async_add_entities(AnthemMessageEntity(client, zone, entry) for zone in (ZONE_MAIN, ZONE_2))


def message_lines(message: str, title: str | None) -> list[str]:
    """Up to two display lines: the title (if any) then the message's lines.

    Each is cut to the LCD's width. ";" ends a command on the wire, so it's
    replaced, and anything outside printable ASCII becomes "?".
    """
    lines = ([title] if title else []) + message.splitlines()
    cleaned = []
    for line in lines:
        text = "".join(c if " " <= c <= "~" else "?" for c in line.replace(";", ","))
        if text := text.strip()[:MESSAGE_LINE_LENGTH].rstrip():
            cleaned.append(text)
    return cleaned[:2]


class AnthemMessageEntity(AnthemEntity, NotifyEntity):
    """Shows a message briefly on the front panel LCD and the zone's on-screen
    display, then the unit's home screen returns. Unavailable while the zone
    is off, when the unit answers "Main Off" (or "Zone2 Off") instead.
    """

    _attr_translation_key = "message"

    def __init__(self, client: AnthemClient, zone: int, entry: ConfigEntry) -> None:
        self._client = client
        self._entry_id = entry.entry_id
        self.zone = zone
        self._attr_unique_id = f"{entry.data[CONF_ID]}_zone{zone}_message"
        self._attr_device_info = zone_device_info(entry, zone)
        self._attr_available = False  # until the zone reports power
        self._power_on = f"P{zone}P1"
        self._power_off = frozenset({f"P{zone}P0", ZONE_OFF_TEXT[zone], "Unit Off"})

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
        if not connected:
            self._set_available(False)
        else:
            self._client.request_query(f"P{self.zone}P?")

    @callback
    def _handle_message(self, message: str) -> None:
        if message == self._power_on:
            self._set_available(True)
        elif message in self._power_off:
            self._set_available(False)

    @callback
    def _set_available(self, available: bool) -> None:
        if available != self._attr_available:
            self._attr_available = available
            self.async_write_ha_state()

    async def async_send_message(self, message: str, title: str | None = None) -> None:
        lines = message_lines(message, title)
        if not lines:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="empty_message"
            )
        command = ";".join(
            cmd_message(self.zone, n, text) for n, text in enumerate(lines, start=1)
        )
        await self._async_send(command)
