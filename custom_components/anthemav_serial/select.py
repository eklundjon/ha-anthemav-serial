from __future__ import annotations

import logging
import re

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .client import CONNECTION_ERRORS, AnthemClient
from .const import (
    COMPRESSION_MODES,
    CONF_ID,
    DOMAIN,
    FP_BRIGHTNESS,
    PARAMETER_OUT_OF_RANGE,
    REC_MAIN_KEY,
    REC_MAIN_LABEL,
    TUNER_MODES,
    ZONE_MAIN,
    ZONE_OFF_TEXT,
    cmd_compression,
    cmd_fp_brightness,
    cmd_rec_source,
    cmd_tuner_mode,
    connection_signal,
    message_signal,
    source_labels,
)
from .device import processor_device_info, tuner_device_info, zone_device_info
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
    entities: list[SelectEntity] = [
        AnthemTunerModeSelect(client, entry),
        AnthemRecordSourceSelect(client, entry),
        AnthemCompressionSelect(client, entry),
        AnthemBrightnessSelect(client, entry),
    ]
    async_add_entities(entities)


class _AnthemSelectBase(AnthemEntity, SelectEntity):
    """Shared wiring: device info, message subscription, initial query."""

    # True for entities that stay unavailable until the device answers their
    # query, at startup and again after a reconnect; see _handle_connection.
    _available_on_reply = False


    def __init__(self, client: AnthemClient, entry: ConfigEntry) -> None:
        self._client = client
        self._entry_id = entry.entry_id
        # Most selects live on the processor; the tuner one overrides below.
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
        """Send the query that elicits the current value (if any)."""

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
        """Update the current option from a raw device message."""


class AnthemTunerModeSelect(_AnthemSelectBase):
    """Tuner mode (TH): Stereo / Hi-blend / Mono. Stateful."""

    _available_on_reply = True

    _attr_icon = "mdi:radio"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, client: AnthemClient, entry: ConfigEntry) -> None:
        super().__init__(client, entry)
        self._attr_device_info = tuner_device_info(entry)
        self._attr_translation_key = "tuner_mode"
        self._attr_unique_id = f"{entry.data[CONF_ID]}_tuner_mode"
        self._attr_options = list(TUNER_MODES.values())
        self._by_label = {v: k for k, v in TUNER_MODES.items()}
        self._attr_current_option: str | None = None
        self._re = re.compile(r"^TH([012])$")

    async def _request_state(self) -> None:
        self._client.request_query("TH?")

    @callback
    def _handle_message(self, message: str) -> None:
        if m := self._re.match(message):
            option = TUNER_MODES[m.group(1)]
            if option != self._attr_current_option or not self._attr_available:
                self._attr_current_option = option
                self._attr_available = True
                self.async_write_ha_state()

    async def async_select_option(self, option: str) -> None:
        await self._async_send(cmd_tuner_mode(self._by_label[option]))
        self._attr_current_option = option
        self.async_write_ha_state()


class AnthemRecordSourceSelect(_AnthemSelectBase):
    """Record output source (P4S): the inputs plus "Main" (follow main zone).

    The device only reports the record source while the main zone is on: P4S?
    answers "Main Off" otherwise (confirmed against the device). So the select
    is unavailable while main is off and re-queries when main powers on, rather
    than sitting at a stale or perpetually-unknown value.
    """

    _available_on_reply = True

    _attr_icon = "mdi:record-rec"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False  # niche (record/tape routing)

    # Main-zone power-off — also how P4S? replies while main is off.
    _POWER_OFF = frozenset({"P1P0", ZONE_OFF_TEXT[ZONE_MAIN], "Unit Off"})

    def __init__(self, client: AnthemClient, entry: ConfigEntry) -> None:
        super().__init__(client, entry)
        self._attr_translation_key = "record_output"
        self._attr_unique_id = f"{entry.data[CONF_ID]}_rec_source"
        # Main (follow the main zone) plus the renamed, non-hidden inputs.
        self._labels = {REC_MAIN_KEY: REC_MAIN_LABEL, **source_labels(entry.options)}
        self._attr_options = list(self._labels.values())
        self._by_label = {v: k for k, v in self._labels.items()}
        self._attr_current_option: str | None = None
        # P4Sx, or simulcast P4X{audio}{video} (responses are audio-first).
        self._re_s = re.compile(r"^P4S([0-9c-jM])$")
        self._re_x = re.compile(r"^P4X([0-9c-j])[0-9c-j]$")

    async def _request_state(self) -> None:
        self._client.request_query("P4S?")

    @callback
    def _handle_message(self, message: str) -> None:
        if m := (self._re_s.match(message) or self._re_x.match(message)):
            # None for an input hidden in the options: known, just not one of
            # the choices, so the select is available with no current option.
            option = self._labels.get(m.group(1))
            if option != self._attr_current_option or not self._attr_available:
                self._attr_current_option = option
                self._attr_available = True
                self.async_write_ha_state()
        elif message in self._POWER_OFF:
            if self._attr_available:
                self._attr_available = False
                self.async_write_ha_state()
        elif message == "P1P1":
            # Main came on — re-query so the record source repopulates.
            self._client.request_query("P4S?")

    async def async_select_option(self, option: str) -> None:
        await self._async_send(cmd_rec_source(self._by_label[option]))
        self._attr_current_option = option
        self.async_write_ha_state()


class AnthemCompressionSelect(_AnthemSelectBase):
    """Main's dynamic-range compression (P1C): Normal / Reduced / Night.

    Queryable and echoed, but only settable while Main is decoding Dolby
    Digital: otherwise the device refuses with "Parameter Out-of-range"
    (checked on an AVM 50v), which fails the action with a message. Like the
    record output, it's unavailable while Main is off, since P1C? then answers
    "Main Off".
    """

    _available_on_reply = True

    _attr_icon = "mdi:arrow-collapse-vertical"

    _POWER_OFF = frozenset({"P1P0", ZONE_OFF_TEXT[ZONE_MAIN], "Unit Off"})
    _RE = re.compile(r"^P1C([012])$")

    def __init__(self, client: AnthemClient, entry: ConfigEntry) -> None:
        super().__init__(client, entry)
        self._attr_device_info = zone_device_info(entry, ZONE_MAIN)
        self._attr_translation_key = "compression"
        self._attr_unique_id = f"{entry.data[CONF_ID]}_zone1_compression"
        self._attr_options = list(COMPRESSION_MODES.values())
        self._by_label = {v: k for k, v in COMPRESSION_MODES.items()}
        self._attr_current_option: str | None = None

    async def _request_state(self) -> None:
        self._client.request_query("P1C?")

    @callback
    def _handle_message(self, message: str) -> None:
        if m := self._RE.match(message):
            option = COMPRESSION_MODES[m.group(1)]
            if option != self._attr_current_option or not self._attr_available:
                self._attr_current_option = option
                self._attr_available = True
                self.async_write_ha_state()
        elif message in self._POWER_OFF:
            if self._attr_available:
                self._attr_available = False
                self.async_write_ha_state()
        elif message == "P1P1":
            self._client.request_query("P1C?")

    async def async_select_option(self, option: str) -> None:
        command = cmd_compression(self._by_label[option])
        try:
            # The echo updates the state through _handle_message. Setting the
            # current value can match a heartbeat P1C instead of a refusal,
            # which leaves the state right either way.
            reply = await self._client.query_one(
                command, match=lambda m: m in (command, PARAMETER_OUT_OF_RANGE)
            )
        except CONNECTION_ERRORS as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="not_sent"
            ) from err
        if reply == PARAMETER_OUT_OF_RANGE:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="compression_needs_dolby_digital"
            )


class AnthemBrightnessSelect(_AnthemSelectBase, RestoreEntity):
    """Front-panel display brightness (FP): Off / Low / Medium / High.

    Write-only on the device (not queryable), so HA is the source of truth — the
    last set value is restored across restarts rather than coming up unknown.
    """

    _attr_icon = "mdi:brightness-6"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, client: AnthemClient, entry: ConfigEntry) -> None:
        super().__init__(client, entry)
        self._attr_translation_key = "panel_brightness"
        self._attr_unique_id = f"{entry.data[CONF_ID]}_fp_brightness"
        self._attr_options = list(FP_BRIGHTNESS.values())
        self._by_label = {v: k for k, v in FP_BRIGHTNESS.items()}
        self._attr_current_option: str | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) and last.state in self._attr_options:
            self._attr_current_option = last.state

    async def async_select_option(self, option: str) -> None:
        await self._async_send(cmd_fp_brightness(self._by_label[option]))
        self._attr_current_option = option
        self.async_write_ha_state()
