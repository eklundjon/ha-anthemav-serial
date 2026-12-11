"""Tests for AnthemClient."""
from __future__ import annotations

import asyncio
import contextlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import serialx

from custom_components.anthemav_serial.client import AnthemClient

# ── Helpers ────────────────────────────────────────────────────────────────────

def _make_stream(lines: list[bytes] | None = None):
    """Return a (reader, writer) pair with optional read data."""
    reader = MagicMock(spec=asyncio.StreamReader)
    writer = MagicMock(spec=asyncio.StreamWriter)
    writer.is_closing.return_value = False
    writer.write = MagicMock()
    writer.drain = AsyncMock()
    writer.close = MagicMock()
    writer.wait_closed = AsyncMock()
    if lines is not None:
        reader.readline = AsyncMock(side_effect=lines)
    return reader, writer


async def _connected_client(reader, writer, on_message=None, on_connection_lost=None):
    client = AnthemClient(
        url="socket://192.168.1.100:14000",
        baudrate=9600,
        on_message=on_message or (lambda _: None),
        on_connection_lost=on_connection_lost,
    )
    with patch(
        "serialx.open_serial_connection", AsyncMock(return_value=(reader, writer))
    ):
        await client.connect()
    return client


# ── connect ────────────────────────────────────────────────────────────────────

async def test_connect_opens_connection():
    reader, writer = _make_stream()
    with patch(
        "serialx.open_serial_connection", AsyncMock(return_value=(reader, writer))
    ) as mock_open:
        client = AnthemClient("socket://host:14000", 9600, on_message=lambda _: None)
        await client.connect()
    mock_open.assert_called_once_with(url="socket://host:14000", baudrate=9600)
    assert client.connected


async def test_connect_timeout_raises():
    """A gateway that accepts but never completes the open times out."""
    async def hang(**_):
        await asyncio.Event().wait()

    client = AnthemClient("socket://host:14000", 9600, on_message=lambda _: None)
    # The outer limit turns a missing connect timeout into a failure, not a hang.
    async with asyncio.timeout(1):
        with (
            patch("serialx.open_serial_connection", hang),
            patch("custom_components.anthemav_serial.client.CONNECT_TIMEOUT", 0.01),
            pytest.raises(TimeoutError),
        ):
            await client.connect()


# ── send ───────────────────────────────────────────────────────────────────────

async def test_send_writes_command_with_newline():
    reader, writer = _make_stream()
    client = await _connected_client(reader, writer)
    await client.send("P1P?")
    writer.write.assert_called_once_with(b"P1P?\n")


async def test_send_records_last_command():
    reader, writer = _make_stream()
    client = await _connected_client(reader, writer)
    await client.send("P1P1")
    await client.send("P1VM-35.0")
    assert client.last_command == "P1VM-35.0"


async def test_send_reconnects_when_not_connected():
    reader, writer = _make_stream()
    client = AnthemClient("socket://host:14000", 9600, on_message=lambda _: None)
    # No prior connect — send should open the connection automatically.
    with patch("serialx.open_serial_connection", AsyncMock(return_value=(reader, writer))):
        await client.send("P1P?")
    writer.write.assert_called_once_with(b"P1P?\n")


# ── _listen ────────────────────────────────────────────────────────────────────

async def test_listen_dispatches_decoded_messages():
    received = []
    reader, writer = _make_stream(lines=[b"P1P1\n", b""])
    client = await _connected_client(reader, writer, on_message=received.append)
    client._running = True
    await client._listen()
    assert received == ["P1P1"]


async def test_listen_strips_whitespace():
    received = []
    reader, writer = _make_stream(lines=[b"P1P1\r\n", b""])
    client = await _connected_client(reader, writer, on_message=received.append)
    client._running = True
    await client._listen()
    assert received == ["P1P1"]


async def test_listen_ignores_empty_lines():
    received = []
    reader, writer = _make_stream(lines=[b"\n", b"P1P1\n", b""])
    client = await _connected_client(reader, writer, on_message=received.append)
    client._running = True
    await client._listen()
    assert received == ["P1P1"]


async def test_listen_calls_on_connection_lost_on_eof():
    lost = []
    reader, writer = _make_stream(lines=[b""])
    client = await _connected_client(
        reader, writer, on_connection_lost=lambda: lost.append(True)
    )
    client._running = True
    await client._listen()
    assert lost == [True]


async def test_listen_does_not_call_on_connection_lost_when_stopped():
    """A drop that arrives during a clean stop must not fire on_connection_lost."""
    lost = []
    reader, writer = _make_stream()
    client = await _connected_client(
        reader, writer, on_connection_lost=lambda: lost.append(True)
    )

    async def stop_then_eof():
        client._running = False  # stop() lands while the read is pending
        return b""

    reader.readline = AsyncMock(side_effect=stop_then_eof)
    client._running = True
    await client._listen()
    reader.readline.assert_awaited_once()
    assert lost == []


async def test_listen_resolves_pending_queries():
    """Messages matching a pending query prefix must resolve the future."""
    reader, writer = _make_stream(lines=[b"STF1\n", b""])

    client = await _connected_client(reader, writer)
    client._running = True

    fut = asyncio.get_event_loop().create_future()
    client._pending_queries.append((lambda m: m.startswith("STF"), fut))

    await client._listen()

    assert fut.done()
    assert fut.result() == "STF1"


# ── query_one ──────────────────────────────────────────────────────────────────

async def test_query_one_returns_matching_response():
    reader, writer = _make_stream()
    client = await _connected_client(reader, writer)

    async def fake_send(cmd):
        # Simulate the device responding immediately after the command.
        for matcher, fut in list(client._pending_queries):
            if matcher("STF1") and not fut.done():
                fut.set_result("STF1")

    client.send = fake_send
    result = await client.query_one("STF?", "STF")
    assert result == "STF1"


async def test_query_one_returns_none_on_timeout():
    reader, writer = _make_stream()
    client = await _connected_client(reader, writer)
    client.send = AsyncMock()  # no response ever arrives
    result = await client.query_one("STF?", "STF", timeout=0.01)
    assert result is None


async def test_query_one_cleans_up_pending_query_after_timeout():
    reader, writer = _make_stream()
    client = await _connected_client(reader, writer)
    client.send = AsyncMock()
    await client.query_one("STF?", "STF", timeout=0.01)
    assert client._pending_queries == []


async def test_listen_match_predicate_skips_nonmatching():
    """A custom matcher resolves only on a matching line, ignoring earlier pushes."""
    reader, writer = _make_stream(lines=[b"P1P1\n", b"AVM 50v v3.09\n", b""])
    client = await _connected_client(reader, writer)
    client._running = True

    fut = asyncio.get_event_loop().create_future()
    client._pending_queries.append((lambda m: m.startswith("AVM"), fut))

    await client._listen()

    # The unsolicited "P1P1" push must not resolve the identity query.
    assert fut.result() == "AVM 50v v3.09"


# ── reconnection ─────────────────────────────────────────────────────────────────

async def test_reconnect_retries_until_connected():
    reader, writer = _make_stream()
    client = AnthemClient("socket://host:14000", 9600)
    client._running = True
    opens = AsyncMock(side_effect=[OSError("down"), (reader, writer)])
    with patch("serialx.open_serial_connection", opens), patch(
        "custom_components.anthemav_serial.client.asyncio.sleep", AsyncMock()
    ):
        await client._reconnect()
    assert client.connected
    assert opens.call_count == 2


async def test_supervise_reconnects_and_fires_restored():
    """After a drop, the supervisor reconnects and fires on_connection_restored."""
    restored = []
    reader, writer = _make_stream(lines=[b""])  # immediate EOF triggers reconnect
    client = AnthemClient("socket://host:14000", 9600)
    client._reader, client._writer = reader, writer
    client._running = True

    def on_restored():
        restored.append(True)
        client._running = False  # let the supervisor exit after one cycle

    client._on_connection_restored = on_restored

    async def fake_reconnect():
        return  # pretend the reconnect succeeded instantly

    with patch.object(client, "_reconnect", side_effect=fake_reconnect):
        await client._supervise()

    assert restored == [True]


async def test_supervise_propagates_cancellation():
    """HA cancels the background task on shutdown without setting _running=False.
    The read loop must not swallow the cancellation — doing so left _supervise
    reconnecting forever, an unkillable task that segfaulted at teardown.
    """
    reader, writer = _make_stream()
    blocked = asyncio.Event()

    async def _block():
        blocked.set()
        await asyncio.sleep(3600)  # park inside readline until cancelled

    reader.readline = _block
    client = await _connected_client(reader, writer)
    client._running = True
    client._reconnect = AsyncMock()  # would run if the cancel were swallowed

    task = asyncio.create_task(client._supervise())
    await asyncio.wait_for(blocked.wait(), timeout=1)  # we're now inside readline
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1)
    client._reconnect.assert_not_called()


# ── stop ───────────────────────────────────────────────────────────────────────

async def test_stop_closes_writer():
    reader, writer = _make_stream(lines=[b""])
    client = await _connected_client(reader, writer)
    client._running = True
    client._listen_task = asyncio.create_task(client._listen())
    await client.stop()
    writer.close.assert_called_once()
    writer.wait_closed.assert_called_once()
    assert client._writer is None


async def test_stop_sets_running_false():
    reader, writer = _make_stream(lines=[b""])
    client = await _connected_client(reader, writer)
    client._running = True
    client._listen_task = asyncio.create_task(client._listen())
    await client.stop()
    assert not client._running


@pytest.mark.parametrize(
    "error",
    [
        OSError("socket closed by peer"),
        # The esphome:// transport's close cause; not an OSError.
        serialx.SerialException("ESPHome API connection closed"),
    ],
)
async def test_stop_survives_peer_closed_socket(error):
    """wait_closed() re-raises the close cause (e.g. a single-client gateway
    dropping us); stop() must swallow it rather than surface a false error."""
    reader, writer = _make_stream(lines=[b""])
    client = await _connected_client(reader, writer)
    writer.wait_closed = AsyncMock(side_effect=error)
    client._running = True
    client._listen_task = asyncio.create_task(client._listen())
    await client.stop()  # must not raise
    assert client._writer is None


# ── paced queries ────────────────────────────────────────────────────────────────

async def test_request_query_drains_in_order(monkeypatch):
    """Queued queries drain one at a time through send() (paced for the buffer)."""
    import custom_components.anthemav_serial.client as client_mod

    monkeypatch.setattr(client_mod, "QUERY_INTERVAL", 0)
    reader, writer = _make_stream()
    client = await _connected_client(reader, writer)
    sent: list[str] = []

    async def fake_send(cmd):
        sent.append(cmd)

    client.send = fake_send
    task = asyncio.create_task(client._drain_queries())
    for q in ("P1TE?", "P4S?", "P1BM?"):
        client.request_query(q)
    await client._query_queue.join()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert sent == ["P1TE?", "P4S?", "P1BM?"]


async def test_request_query_pump_survives_a_failing_query(monkeypatch):
    """One send error must not kill the pump — later queries still go out."""
    import custom_components.anthemav_serial.client as client_mod

    monkeypatch.setattr(client_mod, "QUERY_INTERVAL", 0)
    reader, writer = _make_stream()
    client = await _connected_client(reader, writer)
    sent: list[str] = []

    async def flaky_send(cmd):
        if cmd == "BOOM":
            raise OSError("send failed")
        sent.append(cmd)

    client.send = flaky_send
    task = asyncio.create_task(client._drain_queries())
    for q in ("P1TE?", "BOOM", "P4S?"):
        client.request_query(q)
    await client._query_queue.join()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert sent == ["P1TE?", "P4S?"]


def test_request_query_skips_a_command_already_waiting():
    """Replies reach every entity, so two asking for the same thing need one send."""
    client = AnthemClient("socket://host:14000", 9600)
    for q in ("TH?", "P4S?", "TH?"):
        client.request_query(q)
    assert client._query_queue.qsize() == 2


async def test_request_query_requeues_once_the_command_went_out(monkeypatch):
    import custom_components.anthemav_serial.client as client_mod

    monkeypatch.setattr(client_mod, "QUERY_INTERVAL", 0)
    client = AnthemClient("socket://host:14000", 9600)
    sent: list[str] = []

    async def fake_send(cmd):
        sent.append(cmd)

    client.send = fake_send
    task = asyncio.create_task(client._drain_queries())
    client.request_query("TH?")
    await client._query_queue.join()
    client.request_query("TH?")  # a later ask, e.g. after power-on
    await client._query_queue.join()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert sent == ["TH?", "TH?"]


async def test_supervise_drops_queued_queries_on_a_drop():
    """Entities queue their own again on reconnect; leftovers would double up."""
    reader, writer = _make_stream(lines=[b""])  # immediate EOF
    client = AnthemClient("socket://host:14000", 9600)
    client._reader, client._writer = reader, writer
    client._running = True
    client.request_query("P1TE?")
    queued_at_reconnect: list[int] = []

    async def fake_reconnect():
        queued_at_reconnect.append(client._query_queue.qsize())
        client._running = False

    with patch.object(client, "_reconnect", side_effect=fake_reconnect):
        await client._supervise()

    assert queued_at_reconnect == [0]
    client.request_query("P1TE?")  # the dedupe set was cleared too
    assert client._query_queue.qsize() == 1


async def test_stop_drops_queued_queries():
    client = AnthemClient("socket://host:14000", 9600)
    client.request_query("P1TE?")
    await client.stop()
    assert client._query_queue.empty()


async def test_stop_cancels_query_task():
    reader, writer = _make_stream()
    client = await _connected_client(reader, writer)
    client._running = True
    client._query_task = asyncio.create_task(client._drain_queries())
    await asyncio.sleep(0)
    await client.stop()
    assert client._query_task.done()


# ── traffic capture (diagnostics) ──────────────────────────────────────────────

async def test_traffic_records_sent_and_received_lines():
    reader, writer = _make_stream(lines=[b"P1P0\n", b""])
    client = await _connected_client(reader, writer)
    client._running = True
    await client.send("P1?")
    await client._listen()

    startup = client.traffic()["startup"]
    assert [line.split(maxsplit=1)[1] for line in startup] == ["> P1?", "< P1P0"]
    assert client.traffic()["recent"] == []


async def test_traffic_keeps_startup_then_a_rolling_recent_window():
    from custom_components.anthemav_serial import client as client_mod

    client = AnthemClient("socket://host:4999", 9600)
    total = client_mod.TRAFFIC_STARTUP_LINES + client_mod.TRAFFIC_RECENT_LINES + 50
    for i in range(total):
        client._record("<", f"M{i}")

    traffic = client.traffic()
    assert len(traffic["startup"]) == client_mod.TRAFFIC_STARTUP_LINES
    assert traffic["startup"][0].endswith("< M0")
    assert len(traffic["recent"]) == client_mod.TRAFFIC_RECENT_LINES
    assert traffic["recent"][-1].endswith(f"< M{total - 1}")
    # The oldest post-startup lines rolled off.
    assert traffic["recent"][0].endswith(f"< M{total - client_mod.TRAFFIC_RECENT_LINES}")


# ── hardening (review_report.md) ─────────────────────────────────────────────────

KEYED_URL = "esphome://proxy.local:6053?port_name=uart1&key=SeCrEtKeY%2B%3D"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (KEYED_URL, "esphome://proxy.local:6053?port_name=uart1&key=REDACTED"),
        ("esphome://proxy.local:6053", "esphome://proxy.local:6053"),
        ("socket://192.168.1.5:4999", "socket://192.168.1.5:4999"),
        ("/dev/ttyUSB0", "/dev/ttyUSB0"),
    ],
)
def test_redact_url(url, expected):
    from custom_components.anthemav_serial.client import redact_url

    assert redact_url(url) == expected
    assert AnthemClient(url, 9600).display_url == expected


async def test_logs_never_carry_the_esphome_key(caplog):
    caplog.set_level("DEBUG", logger="custom_components.anthemav_serial")
    reader, writer = _make_stream(lines=[b"P1P1\n", b""])
    client = AnthemClient(KEYED_URL, 9600, on_connection_lost=lambda: None)
    with patch("serialx.open_serial_connection", AsyncMock(return_value=(reader, writer))):
        await client.connect()
    client._running = True
    await client._listen()  # "Connection closed by ..."
    opens = AsyncMock(side_effect=[OSError("down"), (reader, writer)])
    with patch("serialx.open_serial_connection", opens), patch(
        "custom_components.anthemav_serial.client.asyncio.sleep", AsyncMock()
    ):
        await client._reconnect()  # "Reconnect ... failed", "Reconnected to ..."
    assert "proxy.local" in caplog.text
    assert "SeCrEtKeY" not in caplog.text


async def test_listen_survives_a_byte_that_is_not_utf8():
    """Line noise must not drop the connection: the bad byte is replaced and the
    next line still arrives."""
    received = []
    lost = []
    reader, writer = _make_stream(lines=[b"P1P\xff1\n", b"P1P1\n", b""])
    client = await _connected_client(
        reader, writer, on_message=received.append, on_connection_lost=lambda: lost.append(1)
    )
    client._running = True
    await client._listen()
    assert received == ["P1P�1", "P1P1"]


async def test_reconnect_backs_off_and_warns_once(caplog):
    reader, writer = _make_stream()
    client = AnthemClient("socket://host:14000", 9600)
    client._running = True
    opens = AsyncMock(side_effect=[OSError("down")] * 6 + [(reader, writer)])
    sleep = AsyncMock()
    with patch("serialx.open_serial_connection", opens), patch(
        "custom_components.anthemav_serial.client.asyncio.sleep", sleep
    ):
        await client._reconnect()
    assert [c.args[0] for c in sleep.call_args_list] == [5, 10, 20, 40, 60, 60]
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert client.connected


async def test_send_after_stop_does_not_reopen_the_connection():
    reader, writer = _make_stream()
    client = AnthemClient("socket://host:14000", 9600)
    opens = AsyncMock(return_value=(reader, writer))
    with patch("serialx.open_serial_connection", opens):
        await client.start()
        await client.stop()
        with pytest.raises(ConnectionError):
            await client.send("P1P?")
    assert opens.call_count == 1  # only start() connected


# ── power-up hold ────────────────────────────────────────────────────────────────

async def _listening_client(monkeypatch, *, timeout: float = 5.0):
    """A client reading lines fed through the returned queue, with its pump running."""
    import custom_components.anthemav_serial.client as client_mod

    monkeypatch.setattr(client_mod, "QUERY_INTERVAL", 0)
    monkeypatch.setattr(client_mod, "POWER_UP_SETTLE", 0)
    monkeypatch.setattr(client_mod, "POWER_UP_TIMEOUT", timeout)
    lines: asyncio.Queue[bytes] = asyncio.Queue()
    reader, writer = _make_stream()
    reader.readline = lines.get
    client = await _connected_client(reader, writer)
    client._running = True
    tasks = [asyncio.create_task(client._listen()), asyncio.create_task(client._drain_queries())]
    return client, writer, lines, tasks


def _written(writer) -> list[str]:
    return [c.args[0].decode().strip() for c in writer.write.call_args_list]


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


async def _shutdown(client, tasks) -> None:
    client._running = False
    for task in [*tasks, client._power_up_task]:
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


async def test_power_on_holds_queries_until_the_unit_answers(monkeypatch):
    """Coming out of standby the unit holds its replies ~13 s, and queries sent
    meanwhile get mangled or dropped: a zone turning on holds the queue until
    the unit answers a P{z}Q? probe."""
    client, writer, lines, tasks = await _listening_client(monkeypatch)
    lines.put_nowait(b"P1P0\n")
    lines.put_nowait(b"P1P1\n")
    await _settle()
    client.request_query("P1?")
    await _settle()
    assert _written(writer) == ["P1Q?"]

    lines.put_nowait(b"P1Q\n")
    await client._query_queue.join()
    assert _written(writer) == ["P1Q?", "P1?"]
    await _shutdown(client, tasks)


async def test_power_on_after_unit_off_holds_queries(monkeypatch):
    client, writer, lines, tasks = await _listening_client(monkeypatch)
    lines.put_nowait(b"Unit Off\n")
    lines.put_nowait(b"P2P1\n")
    await _settle()
    client.request_query("P2?")
    await _settle()
    assert _written(writer) == ["P2Q?"]

    lines.put_nowait(b"P2QStereo\n")
    await client._query_queue.join()
    assert _written(writer) == ["P2Q?", "P2?"]
    await _shutdown(client, tasks)


async def test_zone_already_on_at_startup_does_not_hold(monkeypatch):
    """A P1P1 answering the startup P1P? isn't a power-on: no probe, no wait."""
    client, writer, lines, tasks = await _listening_client(monkeypatch)
    lines.put_nowait(b"P1P1\n")
    await _settle()
    client.request_query("P1?")
    await client._query_queue.join()
    assert _written(writer) == ["P1?"]
    await client.wait_ready()  # open
    await _shutdown(client, tasks)


async def test_power_up_hold_gives_up_after_the_timeout(monkeypatch):
    client, writer, lines, tasks = await _listening_client(monkeypatch, timeout=0.05)
    lines.put_nowait(b"P1P0\n")
    lines.put_nowait(b"P1P1\n")
    await _settle()
    client.request_query("P1?")
    await asyncio.wait_for(client._query_queue.join(), 1)
    assert _written(writer) == ["P1Q?", "P1?"]
    await _shutdown(client, tasks)


# ── ESPHome key errors ───────────────────────────────────────────────────────────

def test_is_key_error_finds_the_aioesphomeapi_cause():
    from custom_components.anthemav_serial.client import is_key_error
    from tests.conftest import (
        EncryptionErrorAPIError,
        HandshakeAPIError,
        esphome_error,
        esphome_key_error,
    )

    assert is_key_error(esphome_key_error())
    assert is_key_error(esphome_error(EncryptionErrorAPIError("bad")))  # a subclass
    assert not is_key_error(esphome_error(HandshakeAPIError("timed out")))
    assert not is_key_error(serialx.SerialException("Error connecting"))
    assert not is_key_error(OSError("No route to host"))


async def test_reconnect_reports_a_rejected_key_once(monkeypatch):
    """A key rejected while reconnecting starts reauth once, not every retry."""
    import custom_components.anthemav_serial.client as client_mod
    from tests.conftest import esphome_key_error

    monkeypatch.setattr(client_mod, "RECONNECT_DELAY", 0)
    client = AnthemClient("esphome://proxy.local:6053?key=old", 9600)
    client._running = True
    rejected = MagicMock()
    client.on_key_rejected = rejected
    attempts = 0

    async def connect():
        nonlocal attempts
        attempts += 1
        if attempts < 4:
            raise esphome_key_error()

    client.connect = connect
    await client._reconnect()
    assert attempts == 4
    rejected.assert_called_once()
