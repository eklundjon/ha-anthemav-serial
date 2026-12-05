from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from homeassistant.components.media_player import (
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later

from .client import CONNECTION_ERRORS, AnthemClient
from .const import (
    CONF_ID,
    DOMAIN,
    FOLLOW_MAIN_KEY,
    FOLLOW_MAIN_LABEL,
    SOUND_MODE_BY_NAME,
    SOUND_MODES,
    TUNER_MODES,
    VOLUME_MAX,
    ZONE_1_ONLY_QUERY_SUFFIXES,
    ZONE_2,
    ZONE_3,
    ZONE_EXTRA_ATTRS,
    ZONE_MAIN,
    ZONE_OFF_TEXT,
    cmd_mute,
    cmd_power,
    cmd_sound_mode,
    cmd_source,
    cmd_volume,
    cmd_volume_down,
    cmd_volume_up,
    conf_vol_max,
    conf_vol_min,
    connection_signal,
    message_signal,
    source_labels,
    zone_volume_min,
)
from .device import tuner_device_info, zone_device_info
from .entity import AnthemEntity
from .runtime import AnthemConfigEntry

# Sound-mode names that map to a settable mode (Main zone). Used to decide
# whether the live audio_fx value belongs in the curated sound_mode_list.
_SOUND_MODE_VALUES = frozenset(SOUND_MODES.values())

_LOGGER = logging.getLogger(__name__)

# The extra-attribute burst: each zone waits zone * stagger seconds so the
# zones don't query at once, then sends batches of five this far apart, both to
# stay inside the device's 64-byte buffer. Module-level so tests can zero them.
EXTRA_ATTR_ZONE_STAGGER = 2.0
EXTRA_ATTR_BATCH_GAP = 0.5

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AnthemConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    client = entry.runtime_data.client
    zones = [AnthemZoneEntity(client, zone, entry) for zone in (ZONE_MAIN, ZONE_2, ZONE_3)]
    async_add_entities([*zones, AnthemTunerEntity(client, entry)])


class AnthemZoneEntity(AnthemEntity, MediaPlayerEntity):
    _attr_device_class = MediaPlayerDeviceClass.RECEIVER
    _attr_supported_features = (
        MediaPlayerEntityFeature.TURN_ON
        | MediaPlayerEntityFeature.TURN_OFF
        | MediaPlayerEntityFeature.VOLUME_SET
        | MediaPlayerEntityFeature.VOLUME_STEP
        | MediaPlayerEntityFeature.VOLUME_MUTE
        | MediaPlayerEntityFeature.SELECT_SOURCE
    )

    def __init__(self, client: AnthemClient, zone: int, entry: ConfigEntry) -> None:
        self._client = client
        self.zone = zone
        self._entry_id = entry.entry_id
        self._zone_off_text = ZONE_OFF_TEXT[zone]
        device_id = entry.data[CONF_ID]
        self._attr_name = None  # the zone IS its sub-device
        self._attr_unique_id = f"{device_id}_zone{zone}"
        self._attr_device_info = zone_device_info(entry, zone)
        # Saved limits below the zone's floor (0.5.0 and earlier offered -95.5 dB
        # for every zone) are raised to it; Zones 2/3 stop at -62.5 dB.
        floor = zone_volume_min(zone)
        self._vol_min: float = max(entry.options.get(conf_vol_min(zone), floor), floor)
        self._vol_max: float = entry.options.get(conf_vol_max(zone), VOLUME_MAX)
        if self._vol_max <= self._vol_min:
            self._vol_min, self._vol_max = floor, VOLUME_MAX

        self._attr_available = False
        self._extra_attr_query_active = False
        self._extra_attr_task: asyncio.Task | None = None
        self._attr_state: MediaPlayerState | None = None
        self._attr_volume_level: float | None = None
        self._attr_is_volume_muted: bool | None = None
        self._attr_source: str | None = None
        self._source_id: str | None = None
        self._attr_sound_mode: str | None = None

        # Sound-mode selector is Main-zone only — zones 2/3 are downmix analog
        # with no DSP listening modes (the FX commands are zone-1-only).
        if zone == ZONE_MAIN:
            self._attr_supported_features |= MediaPlayerEntityFeature.SELECT_SOUND_MODE
            self._attr_sound_mode_list = list(SOUND_MODES.values())

        # Source maps built from options; rebuilt on entry reload. Zones 2 and 3
        # can also follow Main (source "M").
        self._sources = source_labels(entry.options)
        if zone != ZONE_MAIN:
            self._sources = {FOLLOW_MAIN_KEY: FOLLOW_MAIN_LABEL, **self._sources}
        self._src = "[0-9c-j]" if zone == ZONE_MAIN else "[0-9c-jM]"
        self._attr_source_list = list(self._sources.values())
        self._source_by_name = {name: idx for idx, name in self._sources.items()}

        # Tone/level trim messages (bass/treble/balance/per-channel level) are
        # owned by the number platform; recognize-and-ignore them here so the
        # zone handler doesn't warn and doesn't carry a duplicate attribute.
        # Main: V[FCRBSL] level, B/T[MFCRB] bass/treble, L[MFRB] balance (NOT VM
        # = master volume or TE = tone enable). Zones 2/3: single B/T/L.
        if zone == ZONE_MAIN:
            self._owned_elsewhere = re.compile(r"^P1(V[FCRBSL]|B[MFCRB]|T[MFCRB]|L[MFRB])\s?[+-]")
        else:
            self._owned_elsewhere = re.compile(rf"^P{zone}[BTL]\s?[+-]")

        # Extra attributes: storage dict + pre-compiled parsers.
        # Sorted longest-suffix-first so e.g. "DF" is tried before "D".
        self._extra_attrs: dict[str, Any] = {}
        self._extra_attr_parsers: list[tuple[re.Pattern[str], str, dict[str, str] | None, bool]] = [
            (re.compile(rf"P{zone}{re.escape(suffix)}(.*)$"), name, enum_map, src_prefix)
            for name, suffix, enum_map, src_prefix in sorted(
                ZONE_EXTRA_ATTRS, key=lambda x: -len(x[1])
            )
        ]

    async def async_added_to_hass(self) -> None:
        """Subscribe to the device stream + connection signal, then query state."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, message_signal(self._entry_id), self._handle_dispatch
            )
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, connection_signal(self._entry_id), self._handle_connection
            )
        )
        self.request_refresh()

    @callback
    def _handle_dispatch(self, message: str) -> None:
        # The router broadcasts everything; act only on this zone's messages.
        if (
            message.startswith(f"P{self.zone}")
            or message == self._zone_off_text
            or message == "Unit Off"
        ):
            self.handle_message(message)

    @callback
    def _handle_connection(self, connected: bool) -> None:
        if connected:
            self.request_refresh()
        else:
            self.mark_unavailable()

    def request_refresh(self) -> None:
        """(Re)request current state. Called on startup and after a reconnect."""
        if not self.hass:
            return
        # Power only: a zone that's on answers P{z}P1, which queries the rest
        # (P{z}?); one that's off has nothing more to report.
        self._client.request_query(f"P{self.zone}P?")
        self._start_extra_attr_query()

    def _start_extra_attr_query(self) -> None:
        """Run the extra-attribute burst in a task the entity can cancel."""
        if self._extra_attr_task is None or self._extra_attr_task.done():
            self._extra_attr_task = self.hass.async_create_task(
                self._async_query_extra_attrs()
            )

    async def async_will_remove_from_hass(self) -> None:
        if self._extra_attr_task is not None:
            self._extra_attr_task.cancel()

    async def _async_query_extra_attrs(self) -> None:
        """Send extra attribute queries in batched stacks after a staggered delay.

        Each zone waits zone*2 seconds so all three don't flood the device at once.
        The device's 64-byte incoming buffer overflows if multiple zones query
        simultaneously. A per-zone guard prevents overlapping bursts when both
        startup and a power-on message trigger a query at once.
        """
        if self._extra_attr_query_active:
            _LOGGER.debug("Zone %s: extra-attr query already in flight — skipping", self.zone)
            return
        self._extra_attr_query_active = True
        try:
            await asyncio.sleep(self.zone * EXTRA_ATTR_ZONE_STAGGER)
            # Sent straight to the unit, not through the paced queue, so wait
            # out a power-up hold here too: queries sent during one get lost.
            await self._client.wait_ready()
            if self._attr_state != MediaPlayerState.ON:
                _LOGGER.debug("Zone %s is off — skipping extra attr queries", self.zone)
                return
            suffixes = [
                suffix for _, suffix, _, _ in ZONE_EXTRA_ATTRS
                if self.zone == ZONE_MAIN or suffix not in ZONE_1_ONLY_QUERY_SUFFIXES
            ]
            # Paced here rather than through request_query: each send is a batch
            # of five, and the 0.5 s gap keeps the 64-byte buffer from overflowing.
            for i in range(0, len(suffixes), 5):
                batch = ";".join(f"P{self.zone}{s}?" for s in suffixes[i:i + 5])
                try:
                    await self._client.send(batch)
                except CONNECTION_ERRORS as err:
                    # The connection dropped; reconnecting re-runs this burst.
                    _LOGGER.debug("Zone %s: extra-attr query stopped: %s", self.zone, err)
                    return
                await asyncio.sleep(EXTRA_ATTR_BATCH_GAP)
        finally:
            self._extra_attr_query_active = False

    def _scale_volume(self, db: float) -> float:
        """Map a device dB level to the 0–1 HA volume scale (configured range)."""
        return max(0.0, min(1.0, (db - self._vol_min) / (self._vol_max - self._vol_min)))

    def handle_message(self, message: str) -> None:
        """Parse a push status message and update entity state."""
        changed = False
        recognized = False  # matched a known pattern, even if the value was unchanged
        z = self.zone

        # Trims (bass/treble/balance/level) are number entities, handled via the
        # dispatcher — silently ignore them here (no attribute, no warning).
        if self._owned_elsewhere.match(message):
            return

        # Zone-off notification ("Main Off"/… instead of P{z}P0 in some contexts,
        # e.g. a query while the zone is off) or a whole-unit power-off.
        if message in (self._zone_off_text, "Unit Off"):
            self._attr_state = MediaPlayerState.OFF
            self._attr_available = True
            changed = True

        # Power: P{z}P{0|1}
        if m := re.match(rf"P{z}P([01])$", message):
            self._attr_state = (
                MediaPlayerState.ON if m.group(1) == "1" else MediaPlayerState.OFF
            )
            self._attr_available = True
            changed = True
            if m.group(1) == "1" and self.hass:
                self._client.request_query(f"P{z}?")
                self._start_extra_attr_query()

        # Volume: P{z}VM{db} (zone 1, e.g. "P1VM-35.0") or P{z}V{db} (zones 2/3, e.g. "P2V-15.0")
        if m := re.match(rf"P{z}VM?([+-]?\d+\.\d+)$", message):
            db = float(m.group(1))
            self._attr_volume_level = self._scale_volume(db)
            changed = True

        # Mute: P{z}M{0|1}
        if m := re.match(rf"P{z}M([01])$", message):
            self._attr_is_volume_muted = m.group(1) == "1"
            changed = True

        # Source: P{z}S{id} or P{z}X{audio}{video} in simulcast mode.
        # Protocol doc: in simulcast responses the first char after X is the audio
        # source and the second is the video source; we track the audio source.
        if m := re.match(rf"P{z}S({self._src})$", message):
            self._source_id = m.group(1)
            self._attr_source = self._sources.get(self._source_id)
            changed = True
        elif m := re.match(rf"P{z}X([0-9c-j])[0-9c-j]$", message):
            self._source_id = m.group(1)  # audio source
            self._attr_source = self._sources.get(self._source_id)
            changed = True

        # Combined zone status: P{z}S{source}V{vol}M{mute}[...] (response to P{z}?)
        # Zone 1 appends extra fields (e.g. D7 for decoder), so no $ anchor.
        # Simulcast variant: P{z}X{audio}{video}V{vol}M{mute}[...]
        # Only an on zone sends it (an off one answers with zone-off text), so
        # it also means the zone is on, P{z}P1 or not.
        if m := re.match(rf"P{z}S({self._src})V([+-]?\d+\.\d+)M([01])", message):
            self._source_id = m.group(1)
            self._attr_source = self._sources.get(self._source_id)
            db = float(m.group(2))
            self._attr_volume_level = self._scale_volume(db)
            self._attr_is_volume_muted = m.group(3) == "1"
            self._attr_state = MediaPlayerState.ON
            self._attr_available = True
            changed = True
        elif m := re.match(rf"P{z}X([0-9c-j])[0-9c-j]V([+-]?\d+\.\d+)M([01])", message):
            self._source_id = m.group(1)  # audio source
            self._attr_source = self._sources.get(self._source_id)
            db = float(m.group(2))
            self._attr_volume_level = self._scale_volume(db)
            self._attr_is_volume_muted = m.group(3) == "1"
            self._attr_state = MediaPlayerState.ON
            self._attr_available = True
            changed = True

        # Extra attributes
        for pattern, attr_name, enum_map, src_prefix in self._extra_attr_parsers:
            if m := pattern.match(message):
                recognized = True
                raw = m.group(1).strip()
                if src_prefix and raw:
                    raw = raw[1:]  # strip leading source-index char
                if not raw:
                    # Empty payload — device acknowledged query with no data (e.g. P1Q)
                    break
                if enum_map is not None:
                    value: Any = enum_map.get(raw, raw)
                else:
                    try:
                        value = float(raw)
                    except ValueError:
                        value = raw
                # The device re-emits unchanged status as a heartbeat (e.g. a
                # flood of identical P1C0/P1TE0); only flag a state write when
                # the value actually moved.
                if self._extra_attrs.get(attr_name) != value:
                    self._extra_attrs[attr_name] = value
                    changed = True
                break

        # Mirror the live audio effect (P{z}E) into sound_mode on the Main zone.
        # Only surface it when it's one of the curated, settable modes; for an
        # exotic/format-specific mode the selector simply shows nothing selected.
        if z == ZONE_MAIN:
            fx = self._extra_attrs.get("audio_fx")
            desired = fx if fx in _SOUND_MODE_VALUES else None
            if desired != self._attr_sound_mode:
                self._attr_sound_mode = desired
                changed = True

        if changed and self.hass:
            self.async_write_ha_state()
        elif not changed and not recognized:
            _LOGGER.warning("Zone %s: unrecognized message %r", self.zone, message)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return dict(self._extra_attrs)

    def mark_unavailable(self) -> None:
        self._attr_available = False
        if self.hass:
            self.async_write_ha_state()

    # --- Commands ---

    async def async_turn_on(self) -> None:
        await self._async_send(cmd_power(self.zone, True))

    async def async_turn_off(self) -> None:
        await self._async_send(cmd_power(self.zone, False))

    async def async_set_volume_level(self, volume: float) -> None:
        db = volume * (self._vol_max - self._vol_min) + self._vol_min
        await self._async_send(cmd_volume(self.zone, db))

    async def async_volume_up(self) -> None:
        # Use the device's native step rather than the base class's 10% nudge.
        await self._async_send(cmd_volume_up(self.zone))

    async def async_volume_down(self) -> None:
        await self._async_send(cmd_volume_down(self.zone))

    async def async_mute_volume(self, mute: bool) -> None:
        await self._async_send(cmd_mute(self.zone, mute))

    async def async_select_source(self, source: str) -> None:
        source_id = self._source_by_name.get(source)
        if source_id is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unknown_source",
                translation_placeholders={"source": source},
            )
        _LOGGER.debug("Zone %s: selecting source %r (id=%s)", self.zone, source, source_id)
        await self._async_send(cmd_source(self.zone, source_id))
        if source_id == FOLLOW_MAIN_KEY:
            # Every other source is echoed back, but P{z}SM isn't (checked on an
            # AVM 50v), so ask; the device then answers P{z}SM.
            self._client.request_query(f"P{self.zone}S?")

    async def async_select_sound_mode(self, sound_mode: str) -> None:
        mode = SOUND_MODE_BY_NAME.get(sound_mode)
        if mode is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unknown_sound_mode",
                translation_placeholders={"sound_mode": sound_mode},
            )
        if self._source_id is None:
            # P{z}E sets the effect for the active source, so we need to know it.
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="sound_mode_needs_source"
            )
        await self._async_send(cmd_sound_mode(self.zone, self._source_id, mode))



_TUNER_SOURCE_ID = "4"
# Messages that mean a zone stopped playing (so it's no longer on the tuner).
_ZONE_POWER_OFF = {
    **{f"P{zone}P0": zone for zone in ZONE_OFF_TEXT},
    **{text: zone for zone, text in ZONE_OFF_TEXT.items()},
}


# The tuner's ranges, as the AVM 50v accepts them (it clamps anything outside,
# silently): FM 87.5-107.9 MHz in 0.1, AM 530-1710 kHz in 10.
FM_MIN_TENTHS, FM_MAX_TENTHS = 875, 1079
AM_MIN_KHZ, AM_MAX_KHZ = 530, 1710
# Station changes aren't echoed, and a seek takes a while, so the station is
# asked for this many seconds after one.
TUNER_SEEK_RECHECK = (2.0, 6.0)

_STATION_RE = re.compile(
    r"^\s*(?:(FM|AM)\s*)?(\d+(?:\.\d+)?)\s*(?:MHz|kHz)?\s*$", re.IGNORECASE
)


def tuner_command(station: str) -> str | None:
    """The set command for a station like "FM 101.1", "AM 1010", "101.1" or
    "1010" (the band follows from the number), or None if it isn't one."""
    if (m := _STATION_RE.match(station)) is None:
        return None
    value = float(m.group(2))
    band = (m.group(1) or ("FM" if value < 200 else "AM")).upper()
    if band == "FM":
        tenths = round(value * 10)
        if abs(value * 10 - tenths) > 1e-6 or not FM_MIN_TENTHS <= tenths <= FM_MAX_TENTHS:
            return None
        return f"TFT{tenths // 10}.{tenths % 10}"
    if value != int(value) or int(value) % 10 or not AM_MIN_KHZ <= value <= AM_MAX_KHZ:
        return None
    return f"TAT{int(value)}"


class AnthemTunerEntity(AnthemEntity, MediaPlayerEntity):
    """Built-in tuner — on when any zone has tuner selected as source."""

    _attr_name = None  # the tuner IS its sub-device
    _attr_supported_features = (
        MediaPlayerEntityFeature.NEXT_TRACK
        | MediaPlayerEntityFeature.PREVIOUS_TRACK
        | MediaPlayerEntityFeature.PLAY_MEDIA
    )
    _attr_media_content_type = MediaType.MUSIC

    def __init__(self, client: AnthemClient, entry: ConfigEntry) -> None:
        self._client = client
        self._entry_id = entry.entry_id
        device_id = entry.data[CONF_ID]
        self._attr_unique_id = f"{device_id}_tuner"
        self._attr_device_info = tuner_device_info(entry)
        self._attr_available = False
        self._frequency: str | None = None
        self._tuner_mode: str | None = None
        self._zones_on_tuner: set[int] = set()
        self._attr_state = MediaPlayerState.IDLE

    def _note_zone_source(self, message: str) -> None:
        """Track which zones have the tuner selected, from the broadcast stream.

        The tuner is ON when any zone's source is the tuner (source 4).
        """
        on = self._zones_on_tuner
        # Source select / combined status "P{z}S{x}…" or simulcast "P{z}X{a}{v}".
        # Zones 2/3 may follow Main ("M"); that isn't the tuner as far as this
        # tracks, so it clears the zone.
        if m := re.match(r"^P([123])(?:S|X)([0-9c-jM])", message):
            zone, source = int(m.group(1)), m.group(2)
            (on.add if source == _TUNER_SOURCE_ID else on.discard)(zone)
        elif message in _ZONE_POWER_OFF:
            on.discard(_ZONE_POWER_OFF[message])
        elif message == "Unit Off":
            on.clear()
        else:
            return

        new_state = MediaPlayerState.ON if on else MediaPlayerState.IDLE
        changed = new_state != self._attr_state or not self._attr_available
        self._attr_available = True
        self._attr_state = new_state
        if changed and self.hass:
            self.async_write_ha_state()

    @property
    def media_title(self) -> str | None:
        return self._frequency

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, message_signal(self._entry_id), self._handle_dispatch
            )
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, connection_signal(self._entry_id), self._handle_connection
            )
        )
        self.request_refresh()

    @callback
    def _handle_dispatch(self, message: str) -> None:
        # The tuner's own freq/mode replies vs. the zone-source stream it tracks.
        if message.startswith(("TAT", "TFT", "TH")):
            self.handle_message(message)
        else:
            self._note_zone_source(message)

    @callback
    def _handle_connection(self, connected: bool) -> None:
        if connected:
            self.request_refresh()
        else:
            self._zones_on_tuner.clear()
            self.mark_unavailable()

    def request_refresh(self) -> None:
        """(Re)query the tuner mode and current station. Called on startup and
        after a reconnect."""
        if self.hass:
            self._client.request_query("TH?")
            self._client.request_query("TT?")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = {}
        if self._tuner_mode is not None:
            attrs["tuner_mode"] = self._tuner_mode
        return attrs

    def handle_message(self, message: str) -> None:
        # AM: TAT 530  FM: TFT 87.5  (device includes a space before the value)
        if m := re.match(r"TAT\s*(\d+)$", message):
            self._frequency = f"AM {m.group(1)} kHz"
            self._attr_available = True
        elif m := re.match(r"TFT\s*([\d.]+)$", message):
            self._frequency = f"FM {m.group(1)} MHz"
            self._attr_available = True
        elif m := re.match(r"TH([012])$", message):
            self._tuner_mode = TUNER_MODES[m.group(1)]
            self._attr_available = True
        else:
            _LOGGER.warning("Tuner: unrecognized message %r", message)
            return

        if self.hass:
            self.async_write_ha_state()

    def mark_unavailable(self) -> None:
        self._attr_available = False
        if self.hass:
            self.async_write_ha_state()

    async def async_media_next_track(self) -> None:
        await self._async_send("T+")
        self._recheck_station_after_seek()

    async def async_media_previous_track(self) -> None:
        await self._async_send("T-")
        self._recheck_station_after_seek()

    async def async_play_media(self, media_type: str, media_id: str, **kwargs: Any) -> None:
        """Tune to a station: "FM 101.1", "AM 1010", or just the number."""
        if (command := tuner_command(media_id)) is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unknown_station",
                translation_placeholders={"station": media_id},
            )
        await self._async_send(command)
        # Not echoed (checked on an AVM 50v, Main on and off), so ask.
        self._client.request_query("TT?")

    def _recheck_station_after_seek(self) -> None:
        for delay in TUNER_SEEK_RECHECK:
            self.async_on_remove(async_call_later(self.hass, delay, self._query_station))

    @callback
    def _query_station(self, _now: Any) -> None:
        self._client.request_query("TT?")
