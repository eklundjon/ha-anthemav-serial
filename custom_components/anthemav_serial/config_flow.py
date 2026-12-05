from __future__ import annotations

import importlib
import ipaddress
import logging
import urllib.parse
from collections.abc import Mapping
from typing import Any
from uuid import uuid4

import voluptuous as vol
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_DEVICE, CONF_HOST, CONF_PORT
from homeassistant.core import callback
from homeassistant.helpers import selector

from .client import CONNECTION_ERRORS, AnthemClient, is_key_error, redact_url
from .const import (
    CONF_BAUDRATE,
    CONF_ENCRYPTION_KEY,
    CONF_HIDDEN_SOURCES,
    CONF_ID,
    CONF_MODEL,
    CONF_SW_VERSION,
    CONF_TIME_FORMAT_24HR,
    CONF_TRIGGER_CONTROL,
    CONF_URL,
    DEFAULT_BAUDRATE,
    DEFAULT_ESPHOME_PORT,
    DOMAIN,
    FOLLOW_MAIN_LABEL,
    SELECTABLE_SOURCES,
    TRIGGER_HANDBACK,
    VOLUME_MAX,
    conf_source_name,
    conf_vol_max,
    conf_vol_min,
    is_identity,
    parse_identity,
    zone_volume_min,
)
from .runtime import loaded_client

_LOGGER = logging.getLogger(__name__)


async def _probe(url: str, baudrate: int) -> tuple[str, str] | None:
    """Connect, query device identity, return (model, sw_version), or None if
    the port opened but nothing answered.

    Raises TimeoutError/OSError on connection failure, or any other
    exception for unexpected errors — callers map these to form errors.
    """
    client = AnthemClient(url=url, baudrate=baudrate)
    await client.start()
    try:
        # Match only a line shaped like the identity string, so an unsolicited
        # status push arriving first isn't mistaken for the reply.
        identity = await client.query_one("?", match=is_identity)
    finally:
        await client.stop()
    # A Gen1 unit answers "?" in standby too, so silence means nothing is
    # listening: wrong port, wrong baud rate, or no Anthem behind the gateway.
    return parse_identity(identity) if identity else None


async def _async_try_probe(
    url: str, baudrate: int, errors: dict[str, str]
) -> tuple[str, str] | None:
    """Probe `url`; return (model, sw_version), or None with errors["base"] set."""
    try:
        identity = await _probe(url, baudrate)
    except CONNECTION_ERRORS as err:
        _LOGGER.debug("Probe of %s failed: %s: %s", redact_url(url), type(err).__name__, err)
        errors["base"] = "invalid_key" if is_key_error(err) else "cannot_connect"
        return None
    except Exception:
        _LOGGER.exception("Unexpected error probing %s", redact_url(url))
        errors["base"] = "unknown"
        return None
    if identity is None:
        errors["base"] = "no_response"
    return identity


def _vol_selector(floor: float) -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=floor,
            max=VOLUME_MAX,
            step=0.5,
            mode=selector.NumberSelectorMode.BOX,
            unit_of_measurement="dB",
        )
    )

# Menu options == the per-scheme step ids. Network schemes build a
# "{scheme}://{host}:{port}" serialx URL; "serial" uses a bare device path.
_NETWORK_SCHEMES = ("socket", "rfc2217", "esphome")
_MENU_OPTIONS = ["socket", "rfc2217", "esphome", "serial"]
_DEFAULT_PORT = 4999  # common TCP serial-gateway port (e.g. Global Cache iTach)
_DEFAULT_DEVICE = "/dev/ttyUSB0"
_PORT = vol.All(int, vol.Range(min=1, max=65535))
_BAUDRATE = vol.All(int, vol.Range(min=1))


def _network_schema(host: str = "", port: int = _DEFAULT_PORT) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_HOST, default=host): str,
            vol.Required(CONF_PORT, default=port): _PORT,
        }
    )


def _esphome_schema(
    host: str = "", port: int = DEFAULT_ESPHOME_PORT, key: str = ""
) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_HOST, default=host): str,
            vol.Required(CONF_PORT, default=port): _PORT,
            vol.Optional(
                CONF_ENCRYPTION_KEY, description={"suggested_value": key}
            ): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
            ),
        }
    )


def _serial_schema(device: str = _DEFAULT_DEVICE, baudrate: int = DEFAULT_BAUDRATE) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_DEVICE, default=device): str,
            vol.Required(CONF_BAUDRATE, default=baudrate): _BAUDRATE,
        }
    )


def _parse_url(url: str) -> tuple[str, str, int | None, str]:
    """Split a stored serialx URL into (kind, host, port, device).

    kind is one of the menu options. Network URLs yield host/port; anything
    without a known scheme is treated as a local serial device path.
    """
    for scheme in _NETWORK_SCHEMES:
        if url.startswith(f"{scheme}://"):
            parts = urllib.parse.urlsplit(url)
            try:
                port = parts.port
            except ValueError:
                port = None
            return scheme, parts.hostname or "", port, ""
    return "serial", "", None, url


def _network_url(scheme: str, host: str, port: int) -> str | None:
    """The serialx URL for a host and port, or None if the host isn't usable
    (empty, or carrying a port or path). An IPv6 address goes in brackets."""
    host = host.strip().removeprefix("[").removesuffix("]")
    if ":" in host:
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            return None
        host = f"[{host}]"
    url = f"{scheme}://{host}:{port}"
    try:
        parts = urllib.parse.urlsplit(url)
        usable = bool(parts.hostname) and parts.port == port and not parts.path
    except ValueError:
        usable = False
    return url if usable else None


def _url_key(url: str) -> str:
    """The ESPHome encryption key carried in a serialx URL, or ""."""
    query = urllib.parse.urlparse(url).query
    return urllib.parse.parse_qs(query).get("key", [""])[0]


def _connection_target(url: str) -> tuple[str, ...]:
    """What a URL connects to, for spotting two entries on one connection: the
    host and port for any network scheme (one gateway port reached two ways is
    still one port), the device path otherwise. The ESPHome key doesn't count."""
    kind, host, port, device = _parse_url(url)
    if kind == "serial":
        return ("serial", device)
    return ("network", host.lower(), str(port))


async def _async_esphome_supported(hass) -> bool:
    """Return True if serialx's ESPHome transport can load here.

    It needs aioesphomeapi 44.17 or later, which comes with Home Assistant's own
    ESPHome integration from 2026.5. Requiring it here would fight that
    integration's pin on older Home Assistant versions, so the option is only
    offered where it works.
    """
    try:
        await hass.async_add_executor_job(
            importlib.import_module, "serialx.platforms.serial_esphome"
        )
    except ImportError:
        return False
    return True


def _options_schema(
    current_names: dict[str, str],
    hidden: list[str],
    vol_limits: dict[str, float],
    time_format_24hr: bool,
    trigger_control: bool,
) -> vol.Schema:
    return vol.Schema(
        {
            **{
                vol.Optional(conf_source_name(idx), default=current_names[idx]): str
                for idx in sorted(SELECTABLE_SOURCES)
            },
            vol.Optional(CONF_HIDDEN_SOURCES, default=hidden): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        {"value": idx, "label": current_names[idx]}
                        for idx in sorted(SELECTABLE_SOURCES)
                    ],
                    multiple=True,
                )
            ),
            **{
                vol.Optional(key, default=vol_limits[key]): _vol_selector(zone_volume_min(zone))
                for zone in (1, 2, 3)
                for key in (conf_vol_min(zone), conf_vol_max(zone))
            },
            vol.Optional(CONF_TIME_FORMAT_24HR, default=time_format_24hr): bool,
            vol.Optional(CONF_TRIGGER_CONTROL, default=trigger_control): bool,
        }
    )


_SOURCE_NAME_FIELDS = frozenset(conf_source_name(key) for key in SELECTABLE_SOURCES)


def _strip_source_names(user_input: dict[str, Any]) -> dict[str, Any]:
    return {
        k: (v.strip() if k in _SOURCE_NAME_FIELDS and isinstance(v, str) else v)
        for k, v in user_input.items()
    }


def _source_name_errors(user_input: dict[str, Any]) -> dict[str, str]:
    """Per-field errors for the input names. Names show up in pickers and are
    mapped back to inputs by name, so a visible one must be non-empty, unique,
    and not "Main" (Zone 2/3 and the record output's follow-Main option)."""
    hidden = set(user_input.get(CONF_HIDDEN_SOURCES, []))
    errors: dict[str, str] = {}
    seen: set[str] = set()
    for key in sorted(SELECTABLE_SOURCES):
        field = conf_source_name(key)
        name = user_input.get(field, SELECTABLE_SOURCES[key]).casefold()
        if not name:
            errors[field] = "source_name_empty"
        elif key in hidden:
            continue
        elif name == FOLLOW_MAIN_LABEL.casefold():
            errors[field] = "source_name_reserved"
        elif name in seen:
            errors[field] = "source_name_duplicate"
        else:
            seen.add(name)
    return errors


class AnthemSerialConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Anthem Serial."""

    VERSION = 2

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> AnthemSerialOptionsFlow:
        return AnthemSerialOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick a connection type, then collect its details in a sub-step."""
        return self.async_show_menu(
            step_id="user", menu_options=await self._async_menu_options()
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Re-pick the connection type — e.g. to swap to a new gateway.

        The stable CONF_ID is preserved, so the device registry entry and all
        entity history survive moving between e.g. a TCP gateway and an esphome
        serial proxy.
        """
        return self.async_show_menu(
            step_id="reconfigure", menu_options=await self._async_menu_options()
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """The ESPHome device refused the encryption key, the one credential."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        _, host, port, _ = _parse_url(entry.data[CONF_URL])
        errors: dict[str, str] = {}
        if user_input is not None:
            url = f"esphome://{host}:{port}"
            if key := user_input.get(CONF_ENCRYPTION_KEY, "").strip():
                url += "?" + urllib.parse.urlencode({"key": key})
            released = await self._async_release_own_connection(url, entry)
            if await _async_try_probe(url, DEFAULT_BAUDRATE, errors) is not None:
                return self.async_update_reload_and_abort(entry, data_updates={CONF_URL: url})
            if released is not None:
                await self.hass.config_entries.async_setup(released.entry_id)
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_ENCRYPTION_KEY): selector.TextSelector(
                        selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                    )
                }
            ),
            description_placeholders={"host": host},
            errors=errors,
        )

    async def _async_menu_options(self) -> list[str]:
        options = list(_MENU_OPTIONS)
        if not await _async_esphome_supported(self.hass):
            options.remove("esphome")
        return options

    # ── Per-scheme connection steps (shared by add + reconfigure) ────────────

    async def async_step_socket(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_network_step("socket", user_input)

    async def async_step_rfc2217(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_network_step("rfc2217", user_input)

    async def async_step_esphome(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            host, port = user_input[CONF_HOST], user_input[CONF_PORT]
            key = user_input.get(CONF_ENCRYPTION_KEY, "").strip()
            if (url := _network_url("esphome", host, port)) is None:
                errors[CONF_HOST] = "invalid_host"
            else:
                if key:
                    # The key is base64; a "+" would otherwise decode as a space.
                    url += "?" + urllib.parse.urlencode({"key": key})
                result = await self._async_probe_and_finish(url, DEFAULT_BAUDRATE, errors)
                if result is not None:
                    return result
        else:
            host, port = self._network_defaults("esphome")
            key = ""
            if entry := self._reconfigure_entry():
                url = entry.data.get(CONF_URL, "")
                if url.startswith("esphome://"):
                    key = _url_key(url)
        return self.async_show_form(
            step_id="esphome", data_schema=_esphome_schema(host, port, key), errors=errors
        )

    async def _async_network_step(
        self, scheme: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            host, port = user_input[CONF_HOST], user_input[CONF_PORT]
            if (url := _network_url(scheme, host, port)) is None:
                errors[CONF_HOST] = "invalid_host"
            else:
                result = await self._async_probe_and_finish(url, DEFAULT_BAUDRATE, errors)
                if result is not None:
                    return result
        else:
            host, port = self._network_defaults(scheme)
        return self.async_show_form(
            step_id=scheme, data_schema=_network_schema(host, port), errors=errors
        )

    async def async_step_serial(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            device, baudrate = user_input[CONF_DEVICE].strip(), user_input[CONF_BAUDRATE]
            if not device:
                errors[CONF_DEVICE] = "invalid_device"
            else:
                result = await self._async_probe_and_finish(device, baudrate, errors)
                if result is not None:
                    return result
        else:
            device, baudrate = self._serial_defaults()
        return self.async_show_form(
            step_id="serial", data_schema=_serial_schema(device, baudrate), errors=errors
        )

    # ── Helpers ──────────────────────────────────────────────────────────────

    def _reconfigure_entry(self) -> ConfigEntry | None:
        if self.source != SOURCE_RECONFIGURE:
            return None
        return self.hass.config_entries.async_get_entry(self.context["entry_id"])

    def _network_defaults(self, scheme: str) -> tuple[str, int]:
        default_port = DEFAULT_ESPHOME_PORT if scheme == "esphome" else _DEFAULT_PORT
        if entry := self._reconfigure_entry():
            kind, host, port, _ = _parse_url(entry.data.get(CONF_URL, ""))
            if kind == scheme:
                return host, port or default_port
        return "", default_port

    def _serial_defaults(self) -> tuple[str, int]:
        if entry := self._reconfigure_entry():
            kind, _, _, device = _parse_url(entry.data.get(CONF_URL, ""))
            if kind == "serial":
                return device, entry.data.get(CONF_BAUDRATE, DEFAULT_BAUDRATE)
        return _DEFAULT_DEVICE, DEFAULT_BAUDRATE

    async def _async_probe_and_finish(
        self, url: str, baudrate: int, errors: dict[str, str]
    ) -> ConfigFlowResult | None:
        """Probe; on success create/update the entry, else fill `errors`."""
        if self._target_in_use(url):
            # Checked before probing: the other entry holds the connection, so
            # a single-client gateway or serial port would only refuse us.
            if self._reconfigure_entry() is None:
                return self.async_abort(reason="already_configured")
            errors["base"] = "already_configured"
            return None
        # Reconfiguring onto the connection the entry already holds (a new
        # ESPHome key or baud rate, say): a single-client gateway or a serial
        # port would refuse the probe, so let go of it first.
        released = await self._async_release_own_connection(url, self._reconfigure_entry())
        if (identity := await _async_try_probe(url, baudrate, errors)) is not None:
            model, sw_version = identity
            return await self._async_finish(url, baudrate, model, sw_version)
        if released is not None:
            # Back on the old settings until the user gets the new ones right.
            await self.hass.config_entries.async_setup(released.entry_id)
        return None

    async def _async_release_own_connection(
        self, url: str, entry: ConfigEntry | None
    ) -> ConfigEntry | None:
        """Unload `entry` (the one being reconfigured or reauthenticated) if
        `url` reaches the connection it holds. Returns it if it was unloaded."""
        if (
            entry is None
            or entry.state is not ConfigEntryState.LOADED
            or _connection_target(entry.data.get(CONF_URL, "")) != _connection_target(url)
        ):
            return None
        await self.hass.config_entries.async_unload(entry.entry_id)
        return entry

    def _target_in_use(self, url: str) -> bool:
        """True if another entry already connects to the same port or device."""
        target = _connection_target(url)
        own = self._reconfigure_entry()
        return any(
            _connection_target(other.data[CONF_URL]) == target
            for other in self._async_current_entries(include_ignore=False)
            if CONF_URL in other.data and (own is None or other.entry_id != own.entry_id)
        )

    async def _async_finish(
        self, url: str, baudrate: int, model: str, sw_version: str
    ) -> ConfigFlowResult:
        if entry := self._reconfigure_entry():
            new_data = {
                **entry.data,
                CONF_URL: url,
                CONF_BAUDRATE: baudrate,
                CONF_MODEL: model,
                CONF_SW_VERSION: sw_version,
            }
            # The title starts out as the model; keep it if the user renamed it.
            title = model if entry.title == entry.data.get(CONF_MODEL) else entry.title
            self.hass.config_entries.async_update_entry(entry, title=title, data=new_data)
            await self.hass.config_entries.async_reload(entry.entry_id)
            return self.async_abort(reason="reconfigure_successful")

        # No hardware serial number is available from the Gen1 protocol, so the
        # device identity is an opaque random id stored in the entry. It stays
        # stable across reconfigure, keeping the device and its entities intact.
        await self.async_set_unique_id(uuid4().hex)
        entry_data = {
            CONF_ID: self.unique_id,
            CONF_URL: url,
            CONF_BAUDRATE: baudrate,
            CONF_MODEL: model,
            CONF_SW_VERSION: sw_version,
        }
        return self.async_create_entry(title=model, data=entry_data)


class AnthemSerialOptionsFlow(OptionsFlow):
    """Allow the user to rename inputs."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            user_input = _strip_source_names(user_input)
            # A zone whose min >= max would make the volume scaling divide by
            # zero (or invert) in the media_player, so reject it here.
            if any(
                user_input.get(conf_vol_min(z), zone_volume_min(z))
                >= user_input.get(conf_vol_max(z), VOLUME_MAX)
                for z in (1, 2, 3)
            ):
                errors["base"] = "vol_min_not_below_max"
            errors.update(_source_name_errors(user_input))
            if not errors:
                # If trigger control is being turned off, hand the triggers back
                # to their internal auto/condition control before reloading.
                was_on = self.config_entry.options.get(CONF_TRIGGER_CONTROL, False)
                if (
                    was_on
                    and not user_input.get(CONF_TRIGGER_CONTROL, False)
                    and (client := loaded_client(self.config_entry)) is not None
                ):
                    try:
                        await client.send(TRIGGER_HANDBACK)
                    except CONNECTION_ERRORS as err:
                        # Don't block turning the option off. The triggers
                        # stay under RS-232 control until this is resent.
                        _LOGGER.warning(
                            "Could not hand the triggers back to the processor (%s); "
                            "they stay under RS-232 control until trigger control "
                            "is turned on and off again with the device reachable",
                            err,
                        )
                return self.async_create_entry(data=user_input)

        # On a validation re-show, prefill from the rejected input so the user's
        # edits survive; otherwise from saved options.
        prefill = user_input if user_input is not None else self.config_entry.options

        current_names = {
            idx: prefill.get(conf_source_name(idx), default_name)
            for idx, default_name in SELECTABLE_SOURCES.items()
        }
        hidden = prefill.get(CONF_HIDDEN_SOURCES, [])

        if CONF_TIME_FORMAT_24HR in prefill:
            time_format_24hr: bool = prefill[CONF_TIME_FORMAT_24HR]
        else:
            # Query the device for its current clock format setting. The entry
            # may not be set up (e.g. a transient connect failure left it
            # retrying), in which case there's no client — fall back to the
            # saved/default format rather than 500 the options form.
            # A loaded entry whose gateway is down can't answer either; ask only
            # when connected, so the dialog doesn't wait out a connect timeout.
            client = loaded_client(self.config_entry)
            response = None
            if client is not None and client.connected:
                try:
                    response = await client.query_one("STF?", "STF")
                except CONNECTION_ERRORS as err:
                    _LOGGER.debug("Clock format query failed: %s", err)
            time_format_24hr = response == "STF1"
        # A saved minimum below the zone's floor (0.5.0 offered -95.5 dB for
        # every zone) is shown raised to it, so the form doesn't reject it.
        vol_limits: dict[str, float] = {}
        for zone in (1, 2, 3):
            floor = zone_volume_min(zone)
            saved_min = prefill.get(conf_vol_min(zone), floor)
            vol_limits[conf_vol_min(zone)] = max(saved_min, floor)
            vol_limits[conf_vol_max(zone)] = prefill.get(conf_vol_max(zone), VOLUME_MAX)
        trigger_control = prefill.get(CONF_TRIGGER_CONTROL, False)

        return self.async_show_form(
            step_id="init",
            data_schema=_options_schema(
                current_names, hidden, vol_limits, time_format_24hr, trigger_control
            ),
            errors=errors,
        )
