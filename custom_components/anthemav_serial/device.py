"""Device topology helpers.

The processor is one HA device; each zone, the tuner, and the headphone output
are sub-devices linked to it. This lets the UI group entities per function and
lets a user disable a whole zone/feature they don't use.

The link is `via_device_id` (the processor's registry id) where Home Assistant
has it, and `via_device` (its identifier) before that. `via_device` logs a
deprecation warning from 2026.9 and goes away in 2027.8; `via_device_id` isn't
accepted in an entity's device info on the 2025.2 minimum.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.device_registry import DeviceInfo

from .const import CONF_ID, CONF_MODEL, CONF_SW_VERSION, DOMAIN

# TypedDict keys before 2026.11, dataclass fields from it: both in __annotations__.
_HAS_VIA_DEVICE_ID = "via_device_id" in getattr(DeviceInfo, "__annotations__", {})


@dataclass
class AnthemRuntimeData:
    """Set on the config entry once the processor device is registered."""

    processor_device_id: str

_ZONE_LABELS: dict[int, str] = {1: "Main", 2: "Zone 2", 3: "Zone 3"}


def processor_device_info(entry: ConfigEntry) -> DeviceInfo:
    """The processor itself — the parent every sub-device hangs off."""
    return DeviceInfo(
        identifiers={(DOMAIN, entry.data[CONF_ID])},
        name=entry.title,
        manufacturer="Anthem",
        model=entry.data.get(CONF_MODEL),
        sw_version=entry.data.get(CONF_SW_VERSION),
    )


def _sub_device_info(entry: ConfigEntry, suffix: str, label: str) -> DeviceInfo:
    parent: dict[str, Any]
    if _HAS_VIA_DEVICE_ID:
        runtime: AnthemRuntimeData = entry.runtime_data
        parent = {"via_device_id": runtime.processor_device_id}
    else:
        parent = {"via_device": (DOMAIN, entry.data[CONF_ID])}
    return DeviceInfo(
        identifiers={(DOMAIN, f"{entry.data[CONF_ID]}_{suffix}")},
        name=f"{entry.title} {label}",
        manufacturer="Anthem",
        **parent,
    )


def zone_device_info(entry: ConfigEntry, zone: int) -> DeviceInfo:
    return _sub_device_info(entry, f"zone{zone}", _ZONE_LABELS[zone])


def tuner_device_info(entry: ConfigEntry) -> DeviceInfo:
    return _sub_device_info(entry, "tuner", "Tuner")


def headphone_device_info(entry: ConfigEntry) -> DeviceInfo:
    return _sub_device_info(entry, "headphone", "Headphone")
