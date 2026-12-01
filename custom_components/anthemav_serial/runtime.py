"""What a loaded entry keeps on entry.runtime_data."""
from __future__ import annotations

from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry, ConfigEntryState

from .client import AnthemClient


@dataclass
class AnthemRuntimeData:
    """Set once the connection is up and the processor device is registered,
    before the platforms are forwarded."""

    client: AnthemClient
    processor_device_id: str


type AnthemConfigEntry = ConfigEntry[AnthemRuntimeData]


def loaded_client(entry: ConfigEntry) -> AnthemClient | None:
    """The entry's client if it's set up, or None (retrying, disabled, ...)."""
    if entry.state is not ConfigEntryState.LOADED:
        return None
    return entry.runtime_data.client
