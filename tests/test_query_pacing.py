"""Setup against a fake device, through the real client and its paced queue.

The other entity tests route request_query straight to a mock send. This one
keeps the real AnthemClient, so it sees what actually goes out on the wire.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.config_entries import ConfigEntryState

import custom_components.anthemav_serial.client as client_mod
from custom_components.anthemav_serial.const import DOMAIN
from tests.conftest import MOCK_IDENTITY


class FakeAnthem:
    """An AVM in standby: every zone off, otherwise silent but for "?"."""

    REPLIES = {
        "?": [MOCK_IDENTITY],
        "P1P?": ["P1P0"],
        "P2P?": ["P2P0"],
        "P3P?": ["P3P0"],
    }

    def __init__(self) -> None:
        self.sent: list[str] = []
        self._lines: asyncio.Queue[bytes] = asyncio.Queue()
        self.reader = MagicMock(spec=asyncio.StreamReader)
        self.reader.readline = self._lines.get
        self.writer = MagicMock(spec=asyncio.StreamWriter)
        self.writer.is_closing.return_value = False
        self.writer.drain = AsyncMock()
        self.writer.wait_closed = AsyncMock()
        self.writer.write = self._write

    def _write(self, data: bytes) -> None:
        for command in data.decode().replace(";", "\n").split("\n"):
            if command:
                self.sent.append(command)
                for reply in self.REPLIES.get(command, []):
                    self._lines.put_nowait(reply.encode() + b"\n")


async def test_startup_sends_each_query_once(hass, config_entry, monkeypatch):
    # Entities queue ~40 queries within milliseconds, and the pump takes ~4 s
    # to send them. Hold it until setup is done to keep that order without the
    # wait, then drain without pacing.
    monkeypatch.setattr(client_mod, "QUERY_INTERVAL", 0)
    release = asyncio.Event()
    drain = client_mod.AnthemClient._drain_queries

    async def held_drain(self):
        await release.wait()
        await drain(self)

    monkeypatch.setattr(client_mod.AnthemClient, "_drain_queries", held_drain)
    device = FakeAnthem()
    with (
        patch(
            "serialx.open_serial_connection",
            AsyncMock(return_value=(device.reader, device.writer)),
        ),
        patch("custom_components.anthemav_serial.media_player.asyncio.sleep", AsyncMock()),
    ):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        client = hass.data[DOMAIN][config_entry.entry_id]
        release.set()
        await client._query_queue.join()
        await hass.async_block_till_done()

        assert config_entry.state is ConfigEntryState.LOADED
        repeats = {cmd: n for cmd, n in Counter(device.sent).items() if n > 1}
        assert repeats == {}
        # Asked for by the tuner and its mode select; by Main and nothing else
        # while the zone is off.
        assert "TH?" in device.sent
        assert "P1P?" in device.sent
        assert "P1?" not in device.sent

        await hass.config_entries.async_unload(config_entry.entry_id)
