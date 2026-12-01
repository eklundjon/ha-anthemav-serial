"""Diagnostics for the Anthem processor.

Aimed at adding support for a model nobody here has: besides the entry and the
entity states, it carries the device's identity reply and the raw protocol
traffic since the integration connected, which shows how this model answers
every startup query. The gateway address, the ESPHome key and anything derived
from them are redacted.
"""
from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .client import CONNECTION_ERRORS, AnthemClient
from .const import CONF_ID, CONF_URL, DOMAIN, is_identity

# CONF_ID is a random id on new entries, but "host:port" on entries migrated
# from v1, so it is redacted along with the URL. The title is user-editable.
TO_REDACT = {CONF_URL, CONF_ID, "title", "unique_id"}


def _transport(url: str) -> str:
    """socket / rfc2217 / esphome, or serial for a bare device path."""
    return urlsplit(url).scheme or "serial"


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    client: AnthemClient = hass.data[DOMAIN][entry.entry_id]

    # "?" is the documented identity query; it changes nothing on the device.
    try:
        identity = await client.query_one("?", match=is_identity)
    except CONNECTION_ERRORS as err:
        # The type only: serialx's message names the host, which this file
        # otherwise redacts along with the URL.
        identity = f"error: {type(err).__name__}"

    registry = er.async_get(hass)
    entities = []
    for reg_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        state = hass.states.get(reg_entry.entity_id)
        entities.append(
            {
                "entity_id": reg_entry.entity_id,
                "disabled_by": reg_entry.disabled_by,
                "state": state.state if state else None,
                "attributes": dict(state.attributes) if state else None,
            }
        )

    return {
        "entry": async_redact_data(
            {
                "version": entry.version,
                "title": entry.title,
                "unique_id": entry.unique_id,
                "data": dict(entry.data),
                "options": dict(entry.options),
            },
            TO_REDACT,
        ),
        "connection": {
            "transport": _transport(entry.data[CONF_URL]),
            "connected": client.connected,
            "last_command": client.last_command,
        },
        "identity": identity,
        "entities": sorted(entities, key=lambda e: e["entity_id"]),
        "traffic": client.traffic(),
    }
