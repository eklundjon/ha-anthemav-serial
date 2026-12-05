"""Tests for config flow and options flow."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import serialx
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.anthemav_serial.config_flow import (
    _async_esphome_supported,
    _connection_target,
    _network_url,
    _parse_url,
    _url_key,
)
from custom_components.anthemav_serial.const import (
    DEFAULT_BAUDRATE,
    DOMAIN,
    TRIGGER_HANDBACK,
    VOLUME_MAX,
    VOLUME_MIN,
    ZONE23_VOLUME_MIN,
)
from tests.conftest import (
    ENTRY_DATA,
    MOCK_HOST,
    MOCK_ID,
    MOCK_IDENTITY,
    MOCK_MODEL,
    MOCK_PORT,
    MOCK_SW_VERSION,
    MOCK_URL,
)

# ── Config flow (user step) ────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def esphome_supported():
    """Offer the ESPHome option. Whether it's offered depends on the
    aioesphomeapi installed with Home Assistant, which tests don't control."""
    with patch(
        "custom_components.anthemav_serial.config_flow._async_esphome_supported",
        AsyncMock(return_value=True),
    ) as supported:
        yield supported


def _probe_client(identity=MOCK_IDENTITY, start_error=None):
    client = MagicMock()
    client.start = AsyncMock(side_effect=start_error)
    client.stop = AsyncMock()
    client.query_one = AsyncMock(return_value=identity)
    return client


def _patch_client(client):
    return patch(
        "custom_components.anthemav_serial.config_flow.AnthemClient", return_value=client
    )


async def _pick(hass, flow_id, step):
    return await hass.config_entries.flow.async_configure(flow_id, {"next_step_id": step})


async def _add_via(hass, step, fields, client):
    """Drive an add: init -> menu -> pick `step` -> submit `fields`.

    async_setup_entry is stubbed alongside the flow's client. A flow ending in
    CREATE_ENTRY makes Home Assistant set the new entry up straight away, and
    that path builds its own real AnthemClient which would dial MOCK_URL for
    real — `_patch_client` only covers the client the *flow* constructs. These
    tests assert on the flow result rather than on entities, so the setup is
    stubbed out rather than mocked in depth.

    block_till_done sits inside the patch on purpose: entry setup is scheduled,
    so letting it run after the patch lifted would put the real client back and
    fail the test at teardown with "the test opens sockets".
    """
    with (
        _patch_client(client),
        patch(
            "custom_components.anthemav_serial.async_setup_entry",
            AsyncMock(return_value=True),
        ),
    ):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        result = await _pick(hass, result["flow_id"], step)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], fields)
        await hass.async_block_till_done()
        return result


async def test_user_step_shows_menu(hass):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] == FlowResultType.MENU
    assert result["step_id"] == "user"
    assert set(result["menu_options"]) == {"socket", "rfc2217", "esphome", "serial"}


async def test_esphome_is_hidden_where_it_cannot_load(hass, esphome_supported):
    esphome_supported.return_value = False
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert set(result["menu_options"]) == {"socket", "rfc2217", "serial"}


async def test_reconfigure_hides_esphome_where_it_cannot_load(
    hass, config_entry, esphome_supported
):
    esphome_supported.return_value = False
    result = await config_entry.start_reconfigure_flow(hass)
    assert set(result["menu_options"]) == {"socket", "rfc2217", "serial"}


@pytest.mark.parametrize(("error", "expected"), [(None, True), (ImportError, False)])
async def test_esphome_support_follows_whether_serialx_can_load_it(hass, error, expected):
    # The module-level import is the real function; the autouse fixture only
    # replaces the name the flow looks up.
    with patch(
        "custom_components.anthemav_serial.config_flow.importlib.import_module",
        side_effect=error,
    ) as import_module:
        assert await _async_esphome_supported(hass) is expected
    import_module.assert_called_once_with("serialx.platforms.serial_esphome")


async def test_esphome_defaults_to_the_api_port(hass):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await _pick(hass, result["flow_id"], "esphome")
    defaults = {
        str(k): k.default() for k in result["data_schema"].schema if callable(k.default)
    }
    assert defaults == {"host": "", "port": 6053}


async def test_esphome_without_key_builds_bare_url(hass):
    result = await _add_via(
        hass, "esphome", {"host": "proxy.local", "port": 6053}, _probe_client()
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"]["url"] == "esphome://proxy.local:6053"


async def test_esphome_encryption_key_goes_in_the_url(hass):
    key = "AbC+/dEf123="
    result = await _add_via(
        hass,
        "esphome",
        {"host": "proxy.local", "port": 6053, "encryption_key": f" {key} "},
        _probe_client(),
    )
    url = result["data"]["url"]
    # Encoded, so serialx's query parsing gets the key back intact.
    assert url == "esphome://proxy.local:6053?key=AbC%2B%2FdEf123%3D"
    assert _url_key(url) == key
    assert _parse_url(url) == ("esphome", "proxy.local", 6053, "")


async def test_reconfigure_esphome_keeps_the_encryption_key(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**ENTRY_DATA, "url": "esphome://proxy.local:6053?key=AbC%2B%3D"},
        version=2,
    )
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    result = await _pick(hass, result["flow_id"], "esphome")
    fields = {str(k): k for k in result["data_schema"].schema}
    assert fields["host"].default() == "proxy.local"
    assert fields["port"].default() == 6053
    assert fields["encryption_key"].description["suggested_value"] == "AbC+="


async def test_esphome_step_rejects_a_bad_host(hass):
    result = await _add_via(
        hass, "esphome", {"host": "proxy.local:6053", "port": 6053}, _probe_client()
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"host": "invalid_host"}


async def test_esphome_step_says_when_the_key_is_refused(hass):
    from tests.conftest import esphome_key_error

    result = await _add_via(
        hass,
        "esphome",
        {"host": "proxy.local", "port": 6053, "encryption_key": "wrong"},
        _probe_client(start_error=esphome_key_error()),
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_key"}


def _esphome_entry(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=MOCK_MODEL,
        data={**ENTRY_DATA, "url": "esphome://proxy.local:6053?key=old"},
        unique_id=MOCK_ID,
        version=2,
    )
    entry.add_to_hass(hass)
    return entry


async def test_reauth_takes_a_new_key(hass):
    entry = _esphome_entry(hass)
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    assert result["description_placeholders"]["host"] == "proxy.local"
    with (
        _patch_client(_probe_client()),
        patch(
            "custom_components.anthemav_serial.async_setup_entry",
            AsyncMock(return_value=True),
        ) as setup,
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"encryption_key": " New+Key= "}
        )
        await hass.async_block_till_done()
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data["url"] == "esphome://proxy.local:6053?key=New%2BKey%3D"
    assert entry.data["id"] == MOCK_ID
    setup.assert_awaited()  # reloaded with the new key


async def test_reauth_with_an_empty_key_drops_it(hass):
    entry = _esphome_entry(hass)
    result = await entry.start_reauth_flow(hass)
    with (
        _patch_client(_probe_client()),
        patch(
            "custom_components.anthemav_serial.async_setup_entry",
            AsyncMock(return_value=True),
        ),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert entry.data["url"] == "esphome://proxy.local:6053"


async def test_reauth_shows_the_form_again_when_the_key_is_refused(hass):
    from tests.conftest import esphome_key_error

    entry = _esphome_entry(hass)
    result = await entry.start_reauth_flow(hass)
    with _patch_client(_probe_client(start_error=esphome_key_error())):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"encryption_key": "still-wrong"}
        )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "invalid_key"}
    assert entry.data["url"] == "esphome://proxy.local:6053?key=old"


async def test_reauth_of_a_loaded_entry_restores_it_when_the_key_is_refused(
    hass, mock_client
):
    """Reauth started by a reconnect: the entry is loaded, so the flow lets go
    of the connection to probe, and sets the entry up again if that fails."""
    from homeassistant.config_entries import ConfigEntryState

    from tests.conftest import esphome_key_error

    entry = _esphome_entry(hass)
    with patch("custom_components.anthemav_serial.AnthemClient", return_value=mock_client):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        result = await entry.start_reauth_flow(hass)
        with _patch_client(_probe_client(start_error=esphome_key_error())):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {"encryption_key": "still-wrong"}
            )
            await hass.async_block_till_done()
    assert result["errors"] == {"base": "invalid_key"}
    assert entry.state is ConfigEntryState.LOADED
    assert mock_client.stop.await_count == 1  # released for the probe


async def test_socket_step_creates_entry(hass):
    result = await _add_via(hass, "socket", {"host": MOCK_HOST, "port": MOCK_PORT}, _probe_client())
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["title"] == MOCK_MODEL
    assert result["data"]["url"] == MOCK_URL  # socket://MOCK_HOST:MOCK_PORT
    assert result["data"]["baudrate"] == DEFAULT_BAUDRATE
    assert result["data"]["model"] == MOCK_MODEL
    assert result["data"]["sw_version"] == MOCK_SW_VERSION
    assert result["data"]["id"]
    assert result["result"].unique_id == result["data"]["id"]


async def test_socket_step_rejects_a_port_with_no_anthem_behind_it(hass):
    """A Gen1 unit answers "?" even in standby, so silence is a wrong port,
    baud rate or device, not an entry worth creating."""
    result = await _add_via(
        hass, "socket", {"host": MOCK_HOST, "port": MOCK_PORT}, _probe_client(identity=None)
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "no_response"}
    assert hass.config_entries.async_entries(DOMAIN) == []


@pytest.mark.parametrize(
    "error, expected",
    [
        (OSError, "cannot_connect"),
        (TimeoutError, "cannot_connect"),
        # serialx's esphome:// transport raises this, and it isn't an OSError.
        (serialx.SerialException("Error connecting"), "cannot_connect"),
        (RuntimeError("boom"), "unknown"),
    ],
)
async def test_socket_step_connection_errors(hass, error, expected):
    result = await _add_via(
        hass, "socket", {"host": MOCK_HOST, "port": MOCK_PORT}, _probe_client(start_error=error)
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "socket"
    assert result["errors"] == {"base": expected}


async def test_rfc2217_step_builds_url(hass):
    result = await _add_via(hass, "rfc2217", {"host": "gw.local", "port": 5000}, _probe_client())
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"]["url"] == "rfc2217://gw.local:5000"


async def test_serial_step_uses_device_path_as_url(hass):
    result = await _add_via(
        hass, "serial", {"device": "/dev/ttyUSB0", "baudrate": 9600}, _probe_client()
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"]["url"] == "/dev/ttyUSB0"
    assert result["data"]["baudrate"] == 9600


async def test_user_step_allows_multiple_entries(hass, config_entry):
    """No hardware serial number exists, so the id is random per flow run."""
    result = await _add_via(
        hass, "socket", {"host": "10.0.0.5", "port": MOCK_PORT}, _probe_client()
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"]["id"] != config_entry.unique_id


@pytest.mark.parametrize(
    ("step", "fields"),
    [
        ("socket", {"host": MOCK_HOST, "port": MOCK_PORT}),
        # The same gateway port reached another way.
        ("rfc2217", {"host": MOCK_HOST, "port": MOCK_PORT}),
        ("esphome", {"host": MOCK_HOST, "port": MOCK_PORT, "encryption_key": "abc="}),
    ],
)
async def test_user_step_refuses_a_connection_already_in_use(hass, config_entry, step, fields):
    """Checked before probing: the existing entry holds the connection."""
    client = _probe_client()
    result = await _add_via(hass, step, fields, client)
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    client.start.assert_not_called()


async def test_user_step_refuses_a_serial_device_already_in_use(hass):
    MockConfigEntry(
        domain=DOMAIN, title=MOCK_MODEL, data={**ENTRY_DATA, "url": "/dev/ttyUSB0"},
        unique_id="other", version=2,
    ).add_to_hass(hass)
    result = await _add_via(
        hass, "serial", {"device": "/dev/ttyUSB0", "baudrate": 9600}, _probe_client()
    )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"


def test_connection_target_ignores_scheme_case_and_key():
    target = _connection_target("socket://gw.local:4999")
    assert _connection_target("rfc2217://GW.local:4999") == target
    assert _connection_target("esphome://gw.local:4999?key=abc%3D") == target
    assert _connection_target("socket://gw.local:5000") != target
    assert _connection_target("/dev/ttyUSB0") == ("serial", "/dev/ttyUSB0")


def test_parse_url_splits_known_schemes():
    assert _parse_url("socket://1.2.3.4:9999") == ("socket", "1.2.3.4", 9999, "")
    assert _parse_url("rfc2217://gw:5") == ("rfc2217", "gw", 5, "")
    assert _parse_url("esphome://host:6053") == ("esphome", "host", 6053, "")
    assert _parse_url("esphome://host:6053?key=abc") == ("esphome", "host", 6053, "")
    assert _parse_url("/dev/ttyUSB0") == ("serial", "", None, "/dev/ttyUSB0")
    assert _parse_url("socket://[fe80::1]:4999") == ("socket", "fe80::1", 4999, "")


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("gw.local", "socket://gw.local:4999"),
        (" gw.local ", "socket://gw.local:4999"),
        ("fe80::1", "socket://[fe80::1]:4999"),
        ("[fe80::1]", "socket://[fe80::1]:4999"),
        ("", None),
        ("gw.local:4999", None),
        ("gw.local/serial", None),
        ("not::an:ip:v6:", None),
    ],
)
def test_network_url(host, expected):
    assert _network_url("socket", host, 4999) == expected


async def test_socket_step_flags_an_unusable_host(hass):
    client = _probe_client()
    result = await _add_via(hass, "socket", {"host": "gw.local:4999", "port": 4999}, client)
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"host": "invalid_host"}
    client.start.assert_not_called()


async def test_serial_step_flags_a_blank_device(hass):
    result = await _add_via(
        hass, "serial", {"device": "  ", "baudrate": 9600}, _probe_client()
    )
    assert result["errors"] == {"device": "invalid_device"}


@pytest.mark.parametrize(
    ("step", "fields"),
    [
        ("socket", {"host": "gw.local", "port": 0}),
        ("socket", {"host": "gw.local", "port": 65536}),
        ("serial", {"device": "/dev/ttyUSB0", "baudrate": 0}),
    ],
)
async def test_out_of_range_numbers_are_refused(hass, step, fields):
    from homeassistant.data_entry_flow import InvalidData

    with pytest.raises(InvalidData):
        await _add_via(hass, step, fields, _probe_client())


# ── Config flow: reconfigure (swap gateway) ──────────────────────────────────────

async def test_reconfigure_shows_menu(hass, config_entry):
    result = await config_entry.start_reconfigure_flow(hass)
    assert result["type"] == FlowResultType.MENU
    assert result["step_id"] == "reconfigure"


async def test_reconfigure_swaps_connection_type(hass, config_entry):
    """Reconfiguring to a different type rewrites the URL but keeps the id."""
    with _patch_client(_probe_client()), patch(
        "homeassistant.config_entries.ConfigEntries.async_reload", AsyncMock(return_value=True)
    ):
        result = await config_entry.start_reconfigure_flow(hass)
        result = await _pick(hass, result["flow_id"], "serial")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"device": "/dev/ttyUSB1", "baudrate": 9600}
        )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert config_entry.data["url"] == "/dev/ttyUSB1"
    assert config_entry.data["id"] == MOCK_ID  # stable id preserved


async def test_probe_drops_junk_glued_to_the_model(hass):
    """A status reply run into the identity line must not end up in the model."""
    result = await _add_via(
        hass, "socket", {"host": MOCK_HOST, "port": MOCK_PORT},
        _probe_client(identity=f"P1A7{MOCK_IDENTITY}"),
    )
    assert result["title"] == MOCK_MODEL
    assert result["data"]["model"] == MOCK_MODEL


@pytest.mark.parametrize(
    ("title", "expected_title"),
    [
        ("P1A7AVM 50v", MOCK_MODEL),  # still the (bad) model: follows the new one
        ("Theater", "Theater"),  # renamed by the user: kept
    ],
)
async def test_reconfigure_keeps_a_user_set_title(hass, title, expected_title):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=title,
        data={**ENTRY_DATA, "model": "P1A7AVM 50v"},
        unique_id=MOCK_ID,
        version=2,
    )
    entry.add_to_hass(hass)
    with _patch_client(_probe_client()), patch(
        "homeassistant.config_entries.ConfigEntries.async_reload", AsyncMock(return_value=True)
    ):
        result = await entry.start_reconfigure_flow(hass)
        result = await _pick(hass, result["flow_id"], "serial")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"device": "/dev/ttyUSB1", "baudrate": 9600}
        )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["model"] == MOCK_MODEL
    assert entry.title == expected_title


# ── Options flow ───────────────────────────────────────────────────────────────

async def test_options_flow_shows_form(hass, setup_integration):
    config_entry, _mock_client = setup_integration
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "init"


async def test_options_flow_saves_source_names(hass, setup_integration):
    config_entry, _mock_client = setup_integration
    await hass.config_entries.options.async_init(config_entry.entry_id)

    result = await hass.config_entries.options.async_configure(
        hass.config_entries.options.async_progress()[0]["flow_id"],
        user_input={
            "source_0": "Blu-ray",
            "source_1": "2-Ch BAL",
            "source_2": "6-Ch SE",
            "source_3": "Tape",
            "source_4": "Tuner",
            "source_5": "DVD1",
            "source_6": "TV1",
            "source_7": "SAT1",
            "source_8": "VCR",
            "source_9": "AUX",
            "source_d": "DVD2",
            "source_e": "DVD3",
            "source_f": "DVD4",
            "source_g": "TV2",
            "source_h": "TV3",
            "source_i": "TV4",
            "source_j": "SAT2",
            "hidden_sources": [],
            "zone1_vol_min": VOLUME_MIN,
            "zone1_vol_max": VOLUME_MAX,
            "zone2_vol_min": ZONE23_VOLUME_MIN,
            "zone2_vol_max": VOLUME_MAX,
            "zone3_vol_min": ZONE23_VOLUME_MIN,
            "zone3_vol_max": VOLUME_MAX,
            "time_format_24hr": False,
        },
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert config_entry.options["source_0"] == "Blu-ray"


async def test_options_flow_saves_hidden_sources(hass, setup_integration):
    config_entry, _mock_client = setup_integration
    await hass.config_entries.options.async_init(config_entry.entry_id)

    user_input = {
        f"source_{k}": v
        for k, v in [
            ("0", "CD"), ("1", "2-Ch BAL"), ("2", "6-Ch SE"), ("3", "Tape"),
            ("4", "Tuner"), ("5", "DVD1"), ("6", "TV1"), ("7", "SAT1"),
            ("8", "VCR"), ("9", "AUX"), ("d", "DVD2"),
            ("e", "DVD3"), ("f", "DVD4"), ("g", "TV2"), ("h", "TV3"),
            ("i", "TV4"), ("j", "SAT2"),
        ]
    }
    user_input["hidden_sources"] = ["3", "8"]
    user_input["zone1_vol_min"] = VOLUME_MIN
    user_input["zone1_vol_max"] = VOLUME_MAX
    user_input["zone2_vol_min"] = ZONE23_VOLUME_MIN
    user_input["zone2_vol_max"] = VOLUME_MAX
    user_input["zone3_vol_min"] = ZONE23_VOLUME_MIN
    user_input["zone3_vol_max"] = VOLUME_MAX
    user_input["time_format_24hr"] = False

    result = await hass.config_entries.options.async_configure(
        hass.config_entries.options.async_progress()[0]["flow_id"],
        user_input=user_input,
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert config_entry.options["hidden_sources"] == ["3", "8"]


async def test_options_flow_saves_vol_limits(hass, setup_integration):
    config_entry, _mock_client = setup_integration
    await hass.config_entries.options.async_init(config_entry.entry_id)

    user_input = {
        f"source_{k}": v
        for k, v in [
            ("0", "CD"), ("1", "2-Ch BAL"), ("2", "6-Ch SE"), ("3", "Tape"),
            ("4", "Tuner"), ("5", "DVD1"), ("6", "TV1"), ("7", "SAT1"),
            ("8", "VCR"), ("9", "AUX"), ("d", "DVD2"),
            ("e", "DVD3"), ("f", "DVD4"), ("g", "TV2"), ("h", "TV3"),
            ("i", "TV4"), ("j", "SAT2"),
        ]
    }
    user_input["hidden_sources"] = []
    user_input["zone1_vol_min"] = -70.0
    user_input["zone1_vol_max"] = 0.0
    user_input["zone2_vol_min"] = ZONE23_VOLUME_MIN
    user_input["zone2_vol_max"] = VOLUME_MAX
    user_input["zone3_vol_min"] = ZONE23_VOLUME_MIN
    user_input["zone3_vol_max"] = VOLUME_MAX
    user_input["time_format_24hr"] = False

    result = await hass.config_entries.options.async_configure(
        hass.config_entries.options.async_progress()[0]["flow_id"],
        user_input=user_input,
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert config_entry.options["zone1_vol_min"] == -70.0
    assert config_entry.options["zone1_vol_max"] == 0.0


async def test_options_flow_rejects_inverted_vol_limits(hass, setup_integration):
    """A zone whose min >= max is rejected with a form error, not saved."""
    config_entry, _mock_client = setup_integration
    await hass.config_entries.options.async_init(config_entry.entry_id)

    user_input = {
        f"source_{k}": v
        for k, v in [
            ("0", "CD"), ("1", "2-Ch BAL"), ("2", "6-Ch SE"), ("3", "Tape"),
            ("4", "Tuner"), ("5", "DVD1"), ("6", "TV1"), ("7", "SAT1"),
            ("8", "VCR"), ("9", "AUX"), ("d", "DVD2"),
            ("e", "DVD3"), ("f", "DVD4"), ("g", "TV2"), ("h", "TV3"),
            ("i", "TV4"), ("j", "SAT2"),
        ]
    }
    user_input["hidden_sources"] = []
    user_input["zone1_vol_min"] = 0.0    # min >= max → invalid
    user_input["zone1_vol_max"] = -10.0
    user_input["zone2_vol_min"] = ZONE23_VOLUME_MIN
    user_input["zone2_vol_max"] = VOLUME_MAX
    user_input["zone3_vol_min"] = ZONE23_VOLUME_MIN
    user_input["zone3_vol_max"] = VOLUME_MAX
    user_input["time_format_24hr"] = False

    result = await hass.config_entries.options.async_configure(
        hass.config_entries.options.async_progress()[0]["flow_id"],
        user_input=user_input,
    )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "vol_min_not_below_max"}
    assert "zone1_vol_min" not in config_entry.options


def _options_input(**overrides):
    """A complete options submission: default names, nothing hidden, full ranges."""
    from custom_components.anthemav_serial.const import SELECTABLE_SOURCES

    data = {f"source_{k}": v for k, v in SELECTABLE_SOURCES.items()}
    data.update(
        hidden_sources=[],
        zone1_vol_min=VOLUME_MIN, zone1_vol_max=VOLUME_MAX,
        zone2_vol_min=ZONE23_VOLUME_MIN, zone2_vol_max=VOLUME_MAX,
        zone3_vol_min=ZONE23_VOLUME_MIN, zone3_vol_max=VOLUME_MAX,
        time_format_24hr=False,
    )
    data.update(overrides)
    return data


async def _submit_options(hass, entry, user_input):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    return await hass.config_entries.options.async_configure(result["flow_id"], user_input)


@pytest.mark.parametrize(
    ("overrides", "errors"),
    [
        ({"source_0": "  "}, {"source_0": "source_name_empty"}),
        ({"source_0": "main"}, {"source_0": "source_name_reserved"}),
        # The later of the two (in key order) is the one flagged.
        ({"source_0": "DVD1"}, {"source_5": "source_name_duplicate"}),
        ({"source_0": "dvd1 "}, {"source_5": "source_name_duplicate"}),
    ],
)
async def test_options_flow_rejects_unusable_input_names(
    hass, setup_integration, overrides, errors
):
    entry, _ = setup_integration
    result = await _submit_options(hass, entry, _options_input(**overrides))
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == errors


async def test_options_flow_lets_hidden_inputs_share_names(hass, setup_integration):
    """A hidden input isn't in any picker, so its name can't collide. It
    still needs one, since the hide list shows it."""
    entry, _ = setup_integration
    result = await _submit_options(
        hass, entry, _options_input(source_0="DVD1", source_3="Main", hidden_sources=["0", "3"])
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY

    result = await _submit_options(
        hass, entry, _options_input(source_3="", hidden_sources=["3"])
    )
    assert result["errors"] == {"source_3": "source_name_empty"}


async def test_options_flow_strips_input_names(hass, setup_integration):
    entry, _ = setup_integration
    result = await _submit_options(hass, entry, _options_input(source_0=" Blu-ray "))
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options["source_0"] == "Blu-ray"


async def test_options_flow_queries_device_for_time_format_on_first_open(
    hass, setup_integration
):
    """When time_format_24hr is not in options, the flow should call query_one."""
    config_entry, mock_client = setup_integration
    mock_client.query_one = AsyncMock(return_value="STF1")

    await hass.config_entries.options.async_init(config_entry.entry_id)

    mock_client.query_one.assert_called_once_with("STF?", "STF")


async def test_options_flow_falls_back_to_12hr_on_query_timeout(
    hass, setup_integration
):
    config_entry, mock_client = setup_integration
    mock_client.query_one = AsyncMock(return_value=None)

    await hass.config_entries.options.async_init(config_entry.entry_id)
    mock_client.query_one.assert_called_once_with("STF?", "STF")

    # Complete the flow without specifying time_format_24hr so voluptuous
    # fills in the schema default, then verify it was saved as False (12hr).
    flow_id = hass.config_entries.options.async_progress()[0]["flow_id"]
    result = await hass.config_entries.options.async_configure(
        flow_id,
        user_input={
            **{f"source_{k}": v for k, v in [
                ("0", "CD"), ("1", "2-Ch BAL"), ("2", "6-Ch SE"), ("3", "Tape"),
                ("4", "Tuner"), ("5", "DVD1"), ("6", "TV1"), ("7", "SAT1"),
                ("8", "VCR"), ("9", "AUX"), ("d", "DVD2"),
                ("e", "DVD3"), ("f", "DVD4"), ("g", "TV2"), ("h", "TV3"),
                ("i", "TV4"), ("j", "SAT2"),
            ]},
            "hidden_sources": [],
            "zone1_vol_min": VOLUME_MIN, "zone1_vol_max": VOLUME_MAX,
            "zone2_vol_min": ZONE23_VOLUME_MIN, "zone2_vol_max": VOLUME_MAX,
            "zone3_vol_min": ZONE23_VOLUME_MIN, "zone3_vol_max": VOLUME_MAX,
            # time_format_24hr intentionally absent — schema default applies.
        },
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert config_entry.options["time_format_24hr"] is False


async def test_options_flow_skips_the_clock_query_while_disconnected(
    hass, setup_integration
):
    """A loaded entry whose gateway is down: don't wait out a connect timeout."""
    config_entry, mock_client = setup_integration
    mock_client.connected = False
    mock_client.query_one = AsyncMock(side_effect=OSError("down"))

    result = await hass.config_entries.options.async_init(config_entry.entry_id)

    assert result["type"] == FlowResultType.FORM
    mock_client.query_one.assert_not_called()


async def test_options_flow_survives_a_failed_clock_query(hass, setup_integration):
    config_entry, mock_client = setup_integration
    mock_client.query_one = AsyncMock(side_effect=serialx.SerialException("proxy gone"))

    result = await hass.config_entries.options.async_init(config_entry.entry_id)

    assert result["type"] == FlowResultType.FORM


async def test_options_turning_triggers_off_while_disconnected(hass, mock_client, caplog):
    """The trigger handback can't be sent; the option still turns off."""
    from unittest.mock import patch

    entry = MockConfigEntry(
        domain=DOMAIN, title=MOCK_MODEL, data=ENTRY_DATA,
        options={"trigger_control": True, "time_format_24hr": False},
        unique_id=MOCK_ID, version=2,
    )
    entry.add_to_hass(hass)
    with (
        patch("custom_components.anthemav_serial.AnthemClient", return_value=mock_client),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        # Only the handback fails, so the reload that follows can still send.
        async def send(command):
            if command == TRIGGER_HANDBACK:
                raise OSError("down")

        mock_client.send = AsyncMock(side_effect=send)
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={**dict(entry.options), "trigger_control": False},
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options["trigger_control"] is False
    assert "Could not hand the triggers back" in caplog.text


def test_esphome_key_is_a_password_field():
    from homeassistant.helpers import selector

    from custom_components.anthemav_serial.config_flow import _esphome_schema

    key_field = next(
        v for k, v in _esphome_schema().schema.items() if str(k) == "encryption_key"
    )
    assert isinstance(key_field, selector.TextSelector)
    assert key_field.config["type"] == selector.TextSelectorType.PASSWORD


async def test_options_flow_opens_when_entry_not_set_up(hass, config_entry):
    """A failed/retrying setup leaves no client on the entry; the options flow
    must still render its form instead of 500-ing."""
    # config_entry is added to hass but never set up, so it has no runtime
    # data — exactly the state after a transient connect failure.
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert result["type"] == FlowResultType.FORM


async def test_options_flow_uses_stored_time_format_without_querying(
    hass, mock_client
):
    """If time_format_24hr is already in options, device must not be queried."""
    from unittest.mock import patch

    entry = MockConfigEntry(
        domain=DOMAIN,
        title=MOCK_MODEL,
        data=ENTRY_DATA,
        options={"time_format_24hr": True},
        unique_id=MOCK_ID,
        version=2,
    )
    entry.add_to_hass(hass)

    with (
        patch("custom_components.anthemav_serial.AnthemClient", return_value=mock_client),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    mock_client.query_one.reset_mock()  # setup's own identity query
    await hass.config_entries.options.async_init(entry.entry_id)
    mock_client.query_one.assert_not_called()


# ── Reconfigure flow ───────────────────────────────────────────────────────────

async def test_reconfigure_to_same_scheme_prefills_host(hass, config_entry):
    """Picking the current scheme on reconfigure pre-fills its host/port, and a
    successful submit updates the URL while preserving the stable id."""
    original_id = config_entry.data["id"]
    original_unique_id = config_entry.unique_id

    with _patch_client(_probe_client()), patch(
        "homeassistant.config_entries.ConfigEntries.async_reload", AsyncMock(return_value=True)
    ):
        result = await config_entry.start_reconfigure_flow(hass)
        result = await _pick(hass, result["flow_id"], "socket")
        assert result["type"] == FlowResultType.FORM
        # Pre-filled from the current socket URL.
        defaults = {m.schema: m.default() for m in result["data_schema"].schema}
        assert defaults["host"] == MOCK_HOST
        assert defaults["port"] == MOCK_PORT

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "10.0.0.5", "port": 5000}
        )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert config_entry.data["url"] == "socket://10.0.0.5:5000"
    assert config_entry.data["id"] == original_id
    assert config_entry.unique_id == original_unique_id


async def test_reconfigure_connection_error_keeps_entry(hass, config_entry):
    """A failed probe during reconfigure re-shows the form and leaves the entry."""
    with _patch_client(_probe_client(start_error=OSError)):
        result = await config_entry.start_reconfigure_flow(hass)
        result = await _pick(hass, result["flow_id"], "socket")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "bad", "port": 1}
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "socket"
    assert result["errors"] == {"base": "cannot_connect"}
    assert config_entry.data["url"] == MOCK_URL  # untouched on failure


async def test_reconfigure_onto_its_own_connection_lets_go_of_it_first(
    hass, setup_integration
):
    """A single-client gateway would refuse the probe while the entry holds it,
    e.g. when only the ESPHome key or the baud rate changes."""
    from homeassistant.config_entries import ConfigEntryState

    entry, _ = setup_integration
    states_at_probe = []
    probe = _probe_client()
    probe.start = AsyncMock(side_effect=lambda: states_at_probe.append(entry.state))
    with _patch_client(probe):
        result = await entry.start_reconfigure_flow(hass)
        result = await _pick(hass, result["flow_id"], "socket")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": MOCK_HOST, "port": MOCK_PORT}
        )
        await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_successful"
    assert states_at_probe == [ConfigEntryState.NOT_LOADED]
    assert entry.state is ConfigEntryState.LOADED


async def test_failed_reconfigure_onto_its_own_connection_sets_the_entry_back_up(
    hass, setup_integration
):
    from homeassistant.config_entries import ConfigEntryState

    entry, _ = setup_integration
    with _patch_client(_probe_client(start_error=OSError)):
        result = await entry.start_reconfigure_flow(hass)
        result = await _pick(hass, result["flow_id"], "socket")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": MOCK_HOST, "port": MOCK_PORT}
        )
        await hass.async_block_till_done()

    assert result["errors"] == {"base": "cannot_connect"}
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["url"] == MOCK_URL


async def test_reconfigure_to_another_connection_keeps_the_entry_running(
    hass, setup_integration
):
    from homeassistant.config_entries import ConfigEntryState

    entry, _ = setup_integration
    states_at_probe = []
    probe = _probe_client()
    probe.start = AsyncMock(side_effect=lambda: states_at_probe.append(entry.state))
    with _patch_client(probe), patch(
        "homeassistant.config_entries.ConfigEntries.async_reload", AsyncMock(return_value=True)
    ):
        result = await entry.start_reconfigure_flow(hass)
        result = await _pick(hass, result["flow_id"], "socket")
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "10.0.0.5", "port": 4999}
        )

    assert states_at_probe == [ConfigEntryState.LOADED]


async def test_reconfigure_refuses_another_entrys_connection(hass, config_entry):
    other = MockConfigEntry(
        domain=DOMAIN, title="Other", data={**ENTRY_DATA, "url": "socket://10.0.0.5:4999"},
        unique_id="other", version=2,
    )
    other.add_to_hass(hass)
    with _patch_client(_probe_client()):
        result = await config_entry.start_reconfigure_flow(hass)
        result = await _pick(hass, result["flow_id"], "socket")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "10.0.0.5", "port": 4999}
        )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "already_configured"}
    assert config_entry.data["url"] == MOCK_URL


# ── v1 → v2 migration ──────────────────────────────────────────────────────────

async def test_migrate_v1_entry_to_v2(hass, mock_client):
    """A legacy host/port entry migrates to url/baudrate, reusing host:port
    as the stable id so existing entities keep their unique_ids."""
    v1_entry = MockConfigEntry(
        domain=DOMAIN,
        title=MOCK_MODEL,
        data={
            "host": MOCK_HOST,
            "port": MOCK_PORT,
            "model": MOCK_MODEL,
            "sw_version": MOCK_SW_VERSION,
        },
        options={},
        unique_id=f"{MOCK_HOST}:{MOCK_PORT}",
        version=1,
    )
    v1_entry.add_to_hass(hass)

    with (
        patch("custom_components.anthemav_serial.AnthemClient", return_value=mock_client),
    ):
        await hass.config_entries.async_setup(v1_entry.entry_id)
        await hass.async_block_till_done()

    assert v1_entry.version == 2
    assert v1_entry.data["id"] == f"{MOCK_HOST}:{MOCK_PORT}"
    assert v1_entry.data["url"] == f"socket://{MOCK_HOST}:{MOCK_PORT}"
    assert v1_entry.data["baudrate"] == 9600
    assert "host" not in v1_entry.data and "port" not in v1_entry.data
    assert v1_entry.unique_id == f"{MOCK_HOST}:{MOCK_PORT}"


def _foreign_entry():
    """A v1 entry as rsnodgrass/hass-anthemav-serial writes it (same domain)."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="Theater Anthem D2v",
        data={"port": "/dev/ttyUSB0", "series": "d2v", "name": "Theater Anthem D2v"},
        unique_id="/dev/ttyUSB0",
        version=1,
    )


async def test_migrate_refuses_entry_from_other_integration(hass):
    """A foreign v1 entry fails migration with a repair, not a KeyError."""
    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.helpers import issue_registry as ir

    entry = _foreign_entry()
    entry.add_to_hass(hass)
    with patch("custom_components.anthemav_serial.AnthemClient") as client_cls:
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    client_cls.assert_not_called()
    assert entry.state is ConfigEntryState.MIGRATION_ERROR
    assert entry.version == 1
    assert entry.data["port"] == "/dev/ttyUSB0"  # left as found
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"foreign_entry_{entry.entry_id}")
    assert issue is not None
    assert issue.translation_key == "foreign_entry"
    assert issue.translation_placeholders == {"title": "Theater Anthem D2v"}


async def test_removing_foreign_entry_clears_its_repair(hass):
    from homeassistant.helpers import issue_registry as ir

    entry = _foreign_entry()
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    issue_id = f"foreign_entry_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


# ── Options flow: trigger control ────────────────────────────────────────────────

async def test_options_disabling_triggers_hands_back(hass, mock_client):
    """Turning trigger control off sends StE1 to return triggers to auto mode."""
    entry = MockConfigEntry(
        domain=DOMAIN, title=MOCK_MODEL, data=ENTRY_DATA,
        options={"trigger_control": True}, unique_id=MOCK_ID, version=2,
    )
    entry.add_to_hass(hass)
    with (
        patch("custom_components.anthemav_serial.AnthemClient", return_value=mock_client),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    await hass.config_entries.options.async_init(entry.entry_id)
    flow_id = hass.config_entries.options.async_progress()[0]["flow_id"]
    mock_client.send.reset_mock()
    with patch(
        "homeassistant.config_entries.ConfigEntries.async_reload", AsyncMock(return_value=True)
    ):
        result = await hass.config_entries.options.async_configure(
            flow_id, user_input={"trigger_control": False}
        )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert any(c.args == ("StE1",) for c in mock_client.send.call_args_list)
