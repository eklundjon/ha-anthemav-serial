import logging

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from .client import CONNECTION_ERRORS, AnthemClient, is_key_error, redact_url
from .const import (
    CONF_BAUDRATE,
    CONF_ID,
    CONF_MODEL,
    CONF_SW_VERSION,
    CONF_TIME_FORMAT_24HR,
    CONF_URL,
    DEFAULT_BAUDRATE,
    DOMAIN,
    is_identity,
    parse_identity,
)
from .device import processor_device_info
from .router import MessageRouter
from .runtime import AnthemConfigEntry, AnthemRuntimeData

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [
    Platform.MEDIA_PLAYER,
    Platform.REMOTE,
    Platform.SWITCH,
    Platform.SELECT,
    Platform.NUMBER,
    Platform.NOTIFY,
]

# AVM50 day encoding: 1=Sunday … 7=Saturday; Python weekday(): 0=Monday … 6=Sunday
_PYTHON_TO_ANTHEM_DAY = [2, 3, 4, 5, 6, 7, 1]

SERVICE_SYNC_TIME = "sync_time"


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the domain-wide sync_time action once (not per config entry)."""

    async def _handle_sync_time(call: ServiceCall) -> None:
        entries: list[AnthemConfigEntry] = hass.config_entries.async_loaded_entries(DOMAIN)
        if not entries:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="nothing_to_sync"
            )

        now = dt_util.now()
        day_cmd = f"STD{_PYTHON_TO_ANTHEM_DAY[now.weekday()]}"
        failed: list[str] = []
        for entry in entries:
            use_24hr = entry.options.get(CONF_TIME_FORMAT_24HR, False)
            fmt_cmd = "STF1" if use_24hr else "STF0"
            time_str = now.strftime("%H:%M") if use_24hr else now.strftime("%I:%M%p")
            _LOGGER.debug(
                "Sync time on %s: %s;%s;STC%s", entry.title, fmt_cmd, day_cmd, time_str
            )
            # One unreachable processor mustn't keep the others from syncing.
            try:
                await entry.runtime_data.client.send(f"{fmt_cmd};{day_cmd};STC{time_str}")
            except CONNECTION_ERRORS as err:
                _LOGGER.debug("Sync time on %s failed: %s", entry.title, err)
                failed.append(entry.title)
        if failed:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="sync_failed",
                translation_placeholders={"names": ", ".join(failed)},
            )

    hass.services.async_register(
        DOMAIN, SERVICE_SYNC_TIME, _handle_sync_time, schema=vol.Schema({})
    )
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate v1 (host/port, host:port unique_id) to v2 (url/baudrate, id).

    The old `host:port` string is reused verbatim as CONF_ID so existing
    devices and entity history survive the upgrade — only fresh installs
    get a random uuid.
    """
    if entry.version == 1 and CONF_HOST not in entry.data:
        # Another custom integration installs to the same anthemav_serial domain
        # (rsnodgrass/hass-anthemav-serial, whose v1 entries hold a serial
        # `port` and a `series`). Its entries can't be converted, so explain
        # instead of failing with a KeyError.
        _LOGGER.error(
            "Config entry '%s' was created by a different integration that uses the "
            "%s domain; delete it and add the Anthem again",
            entry.title,
            DOMAIN,
        )
        ir.async_create_issue(
            hass,
            DOMAIN,
            _foreign_entry_issue_id(entry),
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="foreign_entry",
            translation_placeholders={"title": entry.title},
        )
        return False

    if entry.version == 1:
        host = entry.data[CONF_HOST]
        port = entry.data[CONF_PORT]
        legacy_id = f"{host}:{port}"
        new_data = {
            k: v for k, v in entry.data.items() if k not in (CONF_HOST, CONF_PORT)
        }
        new_data[CONF_ID] = legacy_id
        new_data[CONF_URL] = f"socket://{host}:{port}"
        new_data[CONF_BAUDRATE] = DEFAULT_BAUDRATE
        hass.config_entries.async_update_entry(
            entry, data=new_data, unique_id=legacy_id, version=2
        )
        _LOGGER.debug(
            "Migrated entry %s to v2 (url=%s)", entry.entry_id, redact_url(new_data[CONF_URL])
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: AnthemConfigEntry) -> bool:
    client = AnthemClient(
        url=entry.data[CONF_URL],
        baudrate=entry.data[CONF_BAUDRATE],
    )
    # Wire the message/connection handler before connecting and before forwarding
    # platforms, so no entity's add-time query reply is lost — every platform
    # subscribes to message_signal and self-filters.
    router = MessageRouter(hass, client, entry.entry_id)
    client.set_handlers(router.dispatch, router.connection_lost, router.connection_restored)
    client.on_key_rejected = lambda: entry.async_start_reauth(hass)
    try:
        await client.start()
    except CONNECTION_ERRORS as err:
        if is_key_error(err):
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="setup_key_rejected",
                translation_placeholders={"url": client.display_url},
            ) from err
        # A transient connect failure (e.g. the gateway briefly unreachable,
        # "No route to host", or a connect timeout) should not permanently fail
        # the entry. Raise ConfigEntryNotReady so HA retries with backoff
        # instead of leaving the entry dead and its options flow stranded.
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="setup_cannot_connect",
            translation_placeholders={"url": client.display_url, "error": str(err)},
        ) from err
    try:
        await _async_finish_setup(hass, entry, client)
    except BaseException as err:
        # The client is connected and its tasks are running; nothing else would
        # stop them if setup ends here.
        await client.stop()
        if isinstance(err, CONNECTION_ERRORS):
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="setup_connection_lost",
                translation_placeholders={"url": client.display_url, "error": str(err)},
            ) from err
        raise
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    return True


async def _async_finish_setup(
    hass: HomeAssistant, entry: ConfigEntry, client: AnthemClient
) -> None:
    """Everything after the connection is up: identity, devices, platforms."""
    await _async_refresh_identity(hass, entry, client)
    # Register the processor before forwarding platforms. The zone, tuner and
    # headphone sub-devices all link to it, and the registry resolves that link
    # only as each child is created — a parent that shows up later is never
    # linked retroactively. Platforms are forwarded concurrently, so leaving the
    # processor to be created as a side effect of whichever entity happens to
    # carry its device_info first makes the topology a race. Its registry id is
    # what the sub-devices' via_device_id needs.
    processor = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, **processor_device_info(entry)
    )
    entry.runtime_data = AnthemRuntimeData(client=client, processor_device_id=processor.id)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)


async def _async_refresh_identity(
    hass: HomeAssistant, entry: ConfigEntry, client: AnthemClient
) -> None:
    """Re-read the model and firmware, so the device info follows a firmware
    update and a model stored with junk in front of it gets repaired.

    Runs before the update listener is registered, so it doesn't trigger a
    reload. The title follows the model only if the user hasn't renamed it.
    """
    reply = await client.query_one("?", match=is_identity)
    if reply is None or (parsed := parse_identity(reply)) is None:
        return  # no answer: keep what setup stored
    model, sw_version = parsed
    if model == entry.data.get(CONF_MODEL) and sw_version == entry.data.get(CONF_SW_VERSION):
        return
    _LOGGER.info(
        "%s reports %s %s (was %s %s)", entry.title, model, sw_version,
        entry.data.get(CONF_MODEL), entry.data.get(CONF_SW_VERSION),
    )
    title = model if entry.title == entry.data.get(CONF_MODEL) else entry.title
    hass.config_entries.async_update_entry(
        entry,
        title=title,
        data={**entry.data, CONF_MODEL: model, CONF_SW_VERSION: sw_version},
    )


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: AnthemConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.client.stop()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop the foreign-entry repair once the user deletes that entry."""
    ir.async_delete_issue(hass, DOMAIN, _foreign_entry_issue_id(entry))


def _foreign_entry_issue_id(entry: ConfigEntry) -> str:
    return f"foreign_entry_{entry.entry_id}"
