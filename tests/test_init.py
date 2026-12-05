"""Tests for __init__.py: setup, unload, and sync_time service."""
from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest
import serialx
from homeassistant.config_entries import ConfigEntryState

from custom_components.anthemav_serial.const import DOMAIN

# ── Setup / unload ─────────────────────────────────────────────────────────────

async def test_setup_entry_starts_client_and_stores_in_hass(
    hass, config_entry, mock_client
):
    with (
        patch("custom_components.anthemav_serial.AnthemClient", return_value=mock_client),
    ):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    mock_client.start.assert_called_once()
    assert config_entry.runtime_data.client is mock_client


@pytest.mark.parametrize(
    "error",
    [
        OSError("No route to host"),
        TimeoutError(),
        # What serialx's esphome:// transport raises; not an OSError.
        serialx.SerialException("Error connecting to proxy.local:6053"),
    ],
)
async def test_setup_retries_when_the_connection_fails(hass, config_entry, mock_client, error):
    """A transport that's down at startup leaves the entry retrying, not failed."""
    mock_client.start = AsyncMock(side_effect=error)
    with patch("custom_components.anthemav_serial.AnthemClient", return_value=mock_client):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_setup_entry_registers_sync_time_service(
    hass, config_entry, mock_client
):
    with (
        patch("custom_components.anthemav_serial.AnthemClient", return_value=mock_client),
    ):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    assert hass.services.has_service(DOMAIN, "sync_time")


async def test_unload_entry_stops_client_and_removes_from_hass(
    hass, setup_integration
):
    config_entry, mock_client = setup_integration
    await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()

    mock_client.stop.assert_called_once()
    assert config_entry.state is ConfigEntryState.NOT_LOADED


# ── sync_time service ──────────────────────────────────────────────────────────

# Anthem day encoding: 1=Sunday, 2=Monday … 7=Saturday
_WEEKDAY_TO_ANTHEM = {
    0: 2,  # Monday
    1: 3,  # Tuesday
    2: 4,  # Wednesday
    3: 5,  # Thursday
    4: 6,  # Friday
    5: 7,  # Saturday
    6: 1,  # Sunday
}


@pytest.mark.parametrize("weekday,expected_day", list(_WEEKDAY_TO_ANTHEM.items()))
async def test_sync_time_sends_correct_day(
    hass, setup_integration, weekday, expected_day
):
    _config_entry, mock_client = setup_integration
    fake_now = datetime(2024, 1, 1 + weekday, 10, 30)  # Monday–Sunday

    with patch("custom_components.anthemav_serial.dt_util") as mock_dt:
        mock_dt.now.return_value = fake_now
        await hass.services.async_call(DOMAIN, "sync_time", {}, blocking=True)

    sent: str = mock_client.send.call_args[0][0]
    assert f"STD{expected_day}" in sent


async def _setup_with_time_format(hass, mock_client, use_24hr):
    """Set up one entry with a given clock-format option (no update-triggered reload)."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from tests.conftest import ENTRY_DATA, MOCK_ID, MOCK_MODEL

    entry = MockConfigEntry(
        domain=DOMAIN, title=MOCK_MODEL, data=ENTRY_DATA,
        options={"time_format_24hr": use_24hr}, unique_id=MOCK_ID, version=2,
    )
    entry.add_to_hass(hass)
    with (
        patch("custom_components.anthemav_serial.AnthemClient", return_value=mock_client),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


async def test_sync_time_12hr_format(hass, mock_client):
    await _setup_with_time_format(hass, mock_client, use_24hr=False)
    fake_now = datetime(2024, 1, 1, 14, 5)  # 14:05 → 02:05PM in 12hr

    with patch("custom_components.anthemav_serial.dt_util") as mock_dt:
        mock_dt.now.return_value = fake_now
        await hass.services.async_call(DOMAIN, "sync_time", {}, blocking=True)

    sent: str = mock_client.send.call_args[0][0]
    assert "STF0" in sent
    assert "STC02:05PM" in sent


async def test_sync_time_24hr_format(hass, mock_client):
    await _setup_with_time_format(hass, mock_client, use_24hr=True)
    fake_now = datetime(2024, 1, 1, 14, 5)

    with patch("custom_components.anthemav_serial.dt_util") as mock_dt:
        mock_dt.now.return_value = fake_now
        await hass.services.async_call(DOMAIN, "sync_time", {}, blocking=True)

    sent: str = mock_client.send.call_args[0][0]
    assert "STF1" in sent
    assert "STC14:05" in sent


async def test_sync_time_no_devices_raises(hass):
    """The service is domain-wide; calling it with no loaded entry errors clearly."""
    from homeassistant.exceptions import ServiceValidationError
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, DOMAIN, {})
    assert hass.services.has_service(DOMAIN, "sync_time")
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "sync_time", {}, blocking=True)
    assert str(err.value) == "No Anthem is loaded to sync"


async def test_sync_time_stacks_all_commands_in_one_send(hass, setup_integration):
    """All three sub-commands must arrive in a single semicolon-separated send."""
    _config_entry, mock_client = setup_integration
    mock_client.send.reset_mock()  # ignore zone queries sent during setup
    fake_now = datetime(2024, 1, 1, 10, 0)  # Monday

    with patch("custom_components.anthemav_serial.dt_util") as mock_dt:
        mock_dt.now.return_value = fake_now
        await hass.services.async_call(DOMAIN, "sync_time", {}, blocking=True)

    assert mock_client.send.call_count == 1
    sent: str = mock_client.send.call_args[0][0]
    parts = sent.split(";")
    assert len(parts) == 3
    assert any(p.startswith("STF") for p in parts)
    assert any(p.startswith("STD") for p in parts)
    assert any(p.startswith("STC") for p in parts)


async def test_sync_time_reaches_the_others_when_one_processor_is_down(hass, mock_client):
    """One unreachable processor is reported, after the rest have synced."""
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.setup import async_setup_component
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from tests.conftest import ENTRY_DATA

    # The action only; the entries are added afterwards so they aren't set up.
    assert await async_setup_component(hass, DOMAIN, {})
    down = MockConfigEntry(
        domain=DOMAIN, title="Theater", data={**ENTRY_DATA, "id": "down"},
        unique_id="down", version=2,
    )
    up = MockConfigEntry(
        domain=DOMAIN, title="Den", data={**ENTRY_DATA, "id": "up", "url": "socket://gw2:4999"},
        unique_id="up", version=2,
    )
    for entry in (down, up):
        entry.add_to_hass(hass)
    from homeassistant.config_entries import ConfigEntryState

    from custom_components.anthemav_serial.runtime import AnthemRuntimeData

    up_client = AsyncMock(send=AsyncMock())
    down_client = AsyncMock(send=AsyncMock(side_effect=OSError("No route to host")))
    for entry, client in ((down, down_client), (up, up_client)):
        entry.runtime_data = AnthemRuntimeData(client=client, processor_device_id="x")
        entry.mock_state(hass, ConfigEntryState.LOADED)

    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(DOMAIN, "sync_time", {}, blocking=True)
    assert str(err.value) == "Couldn't reach Theater to sync the clock"
    up_client.send.assert_awaited_once()


# ── Identity refresh at setup ──────────────────────────────────────────────────

async def _setup_with_identity(hass, mock_client, *, title, model, sw_version, reply):
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from tests.conftest import ENTRY_DATA, MOCK_ID

    entry = MockConfigEntry(
        domain=DOMAIN,
        title=title,
        data={**ENTRY_DATA, "model": model, "sw_version": sw_version},
        unique_id=MOCK_ID,
        version=2,
    )
    entry.add_to_hass(hass)
    mock_client.query_one = AsyncMock(return_value=reply)
    with (
        patch("custom_components.anthemav_serial.AnthemClient", return_value=mock_client),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


async def test_setup_repairs_a_model_stored_with_junk(hass, mock_client):
    """An entry whose model picked up a glued-on status reply is fixed at setup,
    along with its title (still the model) and the processor device."""
    from tests.conftest import MOCK_ID, MOCK_IDENTITY, MOCK_MODEL, get_device

    entry = await _setup_with_identity(
        hass, mock_client, title="P1A7AVM 50v", model="P1A7AVM 50v",
        sw_version="v3.09", reply=MOCK_IDENTITY,
    )

    assert entry.data["model"] == MOCK_MODEL
    assert entry.title == MOCK_MODEL
    assert entry.state is ConfigEntryState.LOADED
    device = get_device(hass, MOCK_ID)
    assert device.model == MOCK_MODEL
    assert device.name == MOCK_MODEL


async def test_setup_follows_a_firmware_update_and_keeps_a_renamed_title(hass, mock_client):
    from tests.conftest import MOCK_MODEL

    entry = await _setup_with_identity(
        hass, mock_client, title="Theater", model=MOCK_MODEL,
        sw_version="v3.00", reply=f"{MOCK_MODEL} v3.09 Aug 21 2012-12:07:09",
    )

    assert entry.data["sw_version"] == "v3.09"
    assert entry.title == "Theater"


async def test_setup_keeps_the_stored_identity_without_a_reply(hass, mock_client):
    entry = await _setup_with_identity(
        hass, mock_client, title="Old", model="Old", sw_version="v1.00", reply=None,
    )

    assert (entry.title, entry.data["model"], entry.data["sw_version"]) == ("Old", "Old", "v1.00")
    assert entry.state is ConfigEntryState.LOADED


async def test_setup_leaves_an_unchanged_identity_alone(hass, mock_client):
    from tests.conftest import MOCK_IDENTITY, MOCK_MODEL, MOCK_SW_VERSION

    real_update = hass.config_entries.async_update_entry
    with patch.object(
        hass.config_entries, "async_update_entry", wraps=real_update
    ) as update:
        entry = await _setup_with_identity(
            hass, mock_client, title="Theater", model=MOCK_MODEL,
            sw_version=MOCK_SW_VERSION, reply=MOCK_IDENTITY,
        )

    assert entry.title == "Theater"
    assert not any(c.kwargs.get("data") for c in update.call_args_list)


async def test_setup_stops_the_client_when_it_fails_after_connecting(
    hass, config_entry, mock_client
):
    """A connection lost during setup (here, the identity query) must not leave
    the connected client and its tasks running."""
    mock_client.query_one = AsyncMock(side_effect=OSError("gone"))
    with patch("custom_components.anthemav_serial.AnthemClient", return_value=mock_client):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert config_entry.reason.startswith("Lost the connection to")
    mock_client.stop.assert_awaited()


async def test_retry_message_hides_the_esphome_key(hass):
    """The ConfigEntryNotReady text is shown in the UI; it must not carry ?key=."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from tests.conftest import ENTRY_DATA, MOCK_ID

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="AVM 50v",
        data={**ENTRY_DATA, "url": "esphome://proxy.local:6053?key=SeCrEtKeY%3D"},
        unique_id=MOCK_ID,
        version=2,
    )
    entry.add_to_hass(hass)
    with patch(
        "serialx.open_serial_connection",
        AsyncMock(side_effect=serialx.SerialException("Error connecting to proxy.local:6053")),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.reason.startswith("Couldn't connect to esphome://proxy.local:6053")
    assert "SeCrEtKeY" not in entry.reason


async def test_a_rejected_esphome_key_starts_reauth(hass):
    from homeassistant.config_entries import SOURCE_REAUTH
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from tests.conftest import ENTRY_DATA, MOCK_ID, esphome_key_error

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="AVM 50v",
        data={**ENTRY_DATA, "url": "esphome://proxy.local:6053?key=OlDkEy%3D"},
        unique_id=MOCK_ID,
        version=2,
    )
    entry.add_to_hass(hass)
    with patch("serialx.open_serial_connection", AsyncMock(side_effect=esphome_key_error())):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert "OlDkEy" not in entry.reason
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]
