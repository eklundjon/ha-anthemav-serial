"""Tests for the config entry diagnostics."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock

import serialx
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.anthemav_serial.diagnostics import async_get_config_entry_diagnostics
from tests.conftest import ENTRY_DATA, MOCK_HOST, MOCK_ID, MOCK_IDENTITY, MOCK_MODEL

TRAFFIC = {"startup": ["    0.012 > P1?", "    0.030 < P1P0"], "recent": []}


async def test_diagnostics_content(hass, setup_integration):
    entry, mock_client = setup_integration
    mock_client.query_one = AsyncMock(return_value=MOCK_IDENTITY)
    mock_client.traffic = lambda: TRAFFIC
    mock_client.last_command = "P1?"

    diag = await async_get_config_entry_diagnostics(hass, entry)

    assert diag["entry"]["data"]["model"] == MOCK_MODEL
    assert diag["connection"] == {
        "transport": "socket",
        "connected": True,
        "last_command": "P1?",
    }
    assert diag["identity"] == MOCK_IDENTITY
    assert diag["traffic"] == TRAFFIC
    ids = [e["entity_id"] for e in diag["entities"]]
    assert "media_player.avm_50v_main" in ids
    assert ids == sorted(ids)
    # The download is JSON; everything in it must serialize.
    json.dumps(diag)


async def test_diagnostics_redacts_address_and_ids(hass, setup_integration):
    entry, mock_client = setup_integration
    mock_client.traffic = lambda: TRAFFIC

    diag = await async_get_config_entry_diagnostics(hass, entry)

    text = json.dumps(diag)
    assert MOCK_HOST not in text
    assert MOCK_ID not in text
    assert diag["entry"]["data"]["url"] == "**REDACTED**"
    assert diag["entry"]["title"] == "**REDACTED**"


async def test_diagnostics_redacts_legacy_host_port_id(hass, mock_client):
    """Entries migrated from v1 use "host:port" as their id; it must not leak."""
    from unittest.mock import patch

    legacy_id = f"{MOCK_HOST}:4999"
    entry = MockConfigEntry(
        domain="anthemav_serial",
        title=MOCK_MODEL,
        data={**ENTRY_DATA, "id": legacy_id},
        unique_id=legacy_id,
        version=2,
    )
    entry.add_to_hass(hass)
    mock_client.traffic = lambda: TRAFFIC
    with (
        patch("custom_components.anthemav_serial.AnthemClient", return_value=mock_client),
        patch("custom_components.anthemav_serial.media_player.asyncio.sleep", AsyncMock()),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    diag = await async_get_config_entry_diagnostics(hass, entry)

    assert MOCK_HOST not in json.dumps(diag)


async def test_diagnostics_survives_a_failed_identity_query(hass, setup_integration):
    entry, mock_client = setup_integration
    mock_client.query_one = AsyncMock(
        side_effect=serialx.SerialException("Error connecting to proxy.local:6053")
    )
    mock_client.traffic = lambda: TRAFFIC

    diag = await async_get_config_entry_diagnostics(hass, entry)

    # The error type only: serialx's message names the host.
    assert diag["identity"] == "error: SerialException"
