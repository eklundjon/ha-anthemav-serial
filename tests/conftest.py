"""Shared fixtures for anthemav_serial tests."""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

# Make custom_components importable from the config directory.
sys.path.insert(0, str(Path(__file__).parent.parent))

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.anthemav_serial.const import DOMAIN

# ── Constants ──────────────────────────────────────────────────────────────────

MOCK_HOST = "192.168.1.100"
MOCK_PORT = 14000
MOCK_URL = f"socket://{MOCK_HOST}:{MOCK_PORT}"
MOCK_BAUDRATE = 9600
MOCK_ID = "0123456789abcdef0123456789abcdef"
MOCK_MODEL = "AVM 50v"
MOCK_SW_VERSION = "v3.09"
MOCK_IDENTITY = f"{MOCK_MODEL} {MOCK_SW_VERSION} Aug 21 2012-12:07:09"
ENTRY_DATA = {
    "id": MOCK_ID,
    "url": MOCK_URL,
    "baudrate": MOCK_BAUDRATE,
    "model": MOCK_MODEL,
    "sw_version": MOCK_SW_VERSION,
}


# aioesphomeapi's errors, by name only: it's not installed in every test venv,
# and the integration matches its errors by class name.
class _APIConnectionError(Exception):
    pass


class HandshakeAPIError(_APIConnectionError):
    pass


class InvalidEncryptionKeyAPIError(HandshakeAPIError):
    pass


class EncryptionErrorAPIError(InvalidEncryptionKeyAPIError):
    pass


def esphome_error(cause: Exception):
    """What serialx's esphome:// transport raises: SerialException, from the
    aioesphomeapi error."""
    import serialx

    err = serialx.SerialException(str(cause))
    err.__cause__ = cause
    return err


def esphome_key_error():
    return esphome_error(InvalidEncryptionKeyAPIError("Invalid encryption key"))


def get_device(hass, identifier: str):
    """The registry device carrying (DOMAIN, identifier), or None.

    device_registry.async_get_device raises from HA 2026.10 (identifiers are no
    longer unique across config entries), its replacements don't exist on the
    2025.2 minimum, and reading registry.devices as a mapping is deprecated too.
    async_entries_for_config_entry works on both.
    """
    from homeassistant.helpers import device_registry as dr

    registry = dr.async_get(hass)
    for entry in hass.config_entries.async_entries(DOMAIN):
        for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
            if (DOMAIN, identifier) in device.identifiers:
                return device
    return None


# ── Required by HA 2021.6+: allow custom components to load during tests ───────

@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


# ── Fixtures ───────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _no_extra_attr_delays(monkeypatch):
    """Zero the extra-attribute burst's pacing, which would otherwise sleep
    ~4.5 s in any test that powers Main on. Patching the constants, rather than
    asyncio.sleep, leaves every other sleep (and sleep(0) yields) real."""
    from custom_components.anthemav_serial import media_player

    monkeypatch.setattr(media_player, "EXTRA_ATTR_ZONE_STAGGER", 0)
    monkeypatch.setattr(media_player, "EXTRA_ATTR_BATCH_GAP", 0)


@pytest.fixture
def mock_client():
    """A MagicMock that looks like an AnthemClient."""
    client = MagicMock()
    client.url = MOCK_URL
    client.display_url = MOCK_URL
    client.baudrate = MOCK_BAUDRATE
    client.last_command = ""
    client.connected = True
    client.connect = AsyncMock()
    client.start = AsyncMock()
    client.stop = AsyncMock()
    client.send = AsyncMock()
    # request_query is the paced query path; route it straight to send so tests
    # observe queries in send.call_args_list. .close() avoids an un-awaited
    # coroutine warning from the AsyncMock send.
    client.request_query = MagicMock(side_effect=lambda cmd: client.send(cmd).close())
    client.query_one = AsyncMock(return_value=None)
    client.wait_ready = AsyncMock()  # no power-up hold in progress
    client._on_message = None
    client._on_connection_lost = None
    client._on_connection_restored = None
    client._pending_queries = []

    # Mirror the real set_handlers(): store handlers so tests can drive routing
    # via client._on_message / client._on_connection_lost / _on_connection_restored.
    def _set_handlers(on_message, on_connection_lost=None, on_connection_restored=None):
        client._on_message = on_message
        if on_connection_lost is not None:
            client._on_connection_lost = on_connection_lost
        if on_connection_restored is not None:
            client._on_connection_restored = on_connection_restored

    client.set_handlers = MagicMock(side_effect=_set_handlers)
    return client


@pytest.fixture
def config_entry(hass):
    """A MockConfigEntry pre-added to hass."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=MOCK_MODEL,
        data=ENTRY_DATA,
        options={},
        unique_id=MOCK_ID,
        version=2,
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
def _enable_default_disabled(monkeypatch):
    """Force entities that ship disabled-by-default to register enabled, so
    behavior tests can see their state. The disabled-by-default flag itself is
    verified in test_devices.py."""
    from custom_components.anthemav_serial.remote import AnthemRemoteEntity
    from custom_components.anthemav_serial.select import AnthemRecordSourceSelect
    from custom_components.anthemav_serial.switch import (
        AnthemAutoTimersSwitch,
        AnthemPanelLockSwitch,
    )

    for cls in (
        AnthemRemoteEntity,
        AnthemRecordSourceSelect,
        AnthemAutoTimersSwitch,
        AnthemPanelLockSwitch,
    ):
        monkeypatch.setattr(cls, "_attr_entity_registry_enabled_default", True)


@pytest.fixture
async def setup_integration(hass, config_entry, mock_client, _enable_default_disabled):
    """Set up the full integration with a mocked AnthemClient.

    The patch stays active for the whole test (yield, not return). Setting
    options fires the entry's update listener, which reloads the entry and runs
    async_setup_entry again — if the patch had already exited, that second setup
    would build a REAL AnthemClient and open a socket to MOCK_URL. Home
    Assistant's test harness blocks that and fails the test at teardown with
    "the test opens sockets".
    """
    from unittest.mock import patch

    with (
        patch("custom_components.anthemav_serial.AnthemClient", return_value=mock_client),
    ):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

        yield config_entry, mock_client
