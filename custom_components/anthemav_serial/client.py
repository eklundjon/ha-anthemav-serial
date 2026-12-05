import asyncio
import contextlib
import logging
import re
import time
from collections import deque
from collections.abc import Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import serialx

from .const import ZONE_OFF_TEXT

_LOGGER = logging.getLogger(__name__)

CONNECT_TIMEOUT = 10
# Reconnect waits RECONNECT_DELAY, doubling after each failure up to
# RECONNECT_MAX_DELAY, so a long outage doesn't retry (and log) every 5 s.
RECONNECT_DELAY = 5
RECONNECT_MAX_DELAY = 60

# What a failed or broken connection raises. Socket, RFC2217 and local serial
# transports raise OSError, but serialx's esphome:// transport translates
# aioesphomeapi's errors into serialx.SerialException, which is not an OSError.
CONNECTION_ERRORS = (OSError, TimeoutError, serialx.SerialException)
# aioesphomeapi's errors for an encryption key the ESPHome device won't take:
# wrong, missing, or sent to a device without encryption. serialx wraps them in
# SerialException and keeps them as the cause. Matched by name, because
# aioesphomeapi is only installed with Home Assistant 2026.5 and later.
_ESPHOME_KEY_ERRORS = frozenset({
    "InvalidAuthAPIError",
    "InvalidEncryptionKeyAPIError",
    "RequiresEncryptionAPIError",
    "EncryptionPlaintextAPIError",
})


def is_key_error(err: BaseException) -> bool:
    """True if a connection failed because the ESPHome device refused the key."""
    seen: set[int] = set()
    current: BaseException | None = err
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if any(cls.__name__ in _ESPHOME_KEY_ERRORS for cls in type(current).__mro__):
            return True
        current = current.__cause__ or current.__context__
    return False
# Seconds between paced state queries. The device's incoming buffer is only 64
# bytes (protocol note 10: "allow time for processing"), so a burst of per-entity
# re-queries on startup / power-on is spaced out rather than fired all at once.
QUERY_INTERVAL = 0.1
# Coming out of standby, the unit holds its replies for ~13 s, starting 0.1 to
# 0.3 s after P{z}P1 (seen on an AVM 50v; not every power-on holds). Queries
# sent meanwhile pile up in its buffer, and past ~190 bytes they are mangled
# ("Invalid Command") or dropped. So when a zone that was off turns on, queries
# wait POWER_UP_SETTLE for any hold to begin, then until the unit answers one
# probe query, or POWER_UP_TIMEOUT at most.
POWER_UP_SETTLE = 1.0
POWER_UP_TIMEOUT = 20.0
_ZONE_POWER = re.compile(r"P([123])P([01])")
# Protocol traffic kept for diagnostics: the first lines after start() (every
# startup query and its reply, i.e. how this model answers) and a rolling window
# of the most recent ones after that.
TRAFFIC_STARTUP_LINES = 500
TRAFFIC_RECENT_LINES = 200


def redact_url(url: str) -> str:
    """The URL with its key hidden, for logs and messages.

    esphome:// URLs carry the device's API encryption key as ?key=. Other
    query parameters (port_name, ...) are kept.
    """
    parts = urlsplit(url)
    if not parts.query:
        return url
    query = [
        (name, "REDACTED" if name == "key" else value)
        for name, value in parse_qsl(parts.query, keep_blank_values=True)
    ]
    return urlunsplit(parts._replace(query=urlencode(query)))


class AnthemClient:
    def __init__(
        self,
        url: str,
        baudrate: int,
        on_message: Callable[[str], None] | None = None,
        on_connection_lost: Callable[[], None] | None = None,
    ):
        # url is any serialx URL: socket://host:port, rfc2217://host:port,
        # esphome://host:port, or a native device path like /dev/ttyUSB0.
        # baudrate only matters for native serial; serialx requires it but
        # ignores it for the TCP-based schemes.
        self.url = url
        self.display_url = redact_url(url)
        self.baudrate = baudrate
        self._on_message: Callable[[str], None] = on_message or (lambda _: None)
        self._on_connection_lost = on_connection_lost
        self._on_connection_restored: Callable[[], None] | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self._listen_task: asyncio.Task | None = None
        self._query_task: asyncio.Task | None = None
        # Paced queue of state queries (drained by _drain_queries, one every
        # QUERY_INTERVAL) so bursts don't overflow the 64-byte device buffer.
        self._query_queue: asyncio.Queue[str] = asyncio.Queue()
        # What's in the queue, so a query several entities ask for (e.g. TH?
        # from the tuner and its mode select) waits there only once.
        self._queued: set[str] = set()
        # Zone power as last reported (True on, False off, absent unknown), to
        # spot a zone turning on; and the gate queries wait on while the unit
        # powers up (set = open).
        self._zone_power: dict[int, bool] = {}
        self._ready = asyncio.Event()
        self._ready.set()
        self._power_up_task: asyncio.Task | None = None
        self._running = False
        # Set by stop(): send() then refuses to reopen the connection, so a task
        # that fires after teardown can't leave a transport behind.
        self._stopped = False
        self.last_command: str = ""
        # Called once per outage when a reconnect fails on the ESPHome key, so
        # the entry can ask for a new one (reauth).
        self.on_key_rejected: Callable[[], None] | None = None
        # Each pending query is a (matcher, future) pair. The first received
        # message for which matcher(message) is True resolves the future.
        self._pending_queries: list[tuple[Callable[[str], bool], asyncio.Future[str]]] = []
        self._traffic_t0: float | None = None
        self._traffic_startup: list[str] = []
        self._traffic_recent: deque[str] = deque(maxlen=TRAFFIC_RECENT_LINES)

    def set_handlers(
        self,
        on_message: Callable[[str], None],
        on_connection_lost: Callable[[], None] | None = None,
        on_connection_restored: Callable[[], None] | None = None,
    ) -> None:
        """Set the message / connection handlers after construction.

        Used by the media_player platform to wire the central message router
        once entities exist. Keeps the constructor's callback optional.
        on_connection_restored fires after the listener reconnects following a
        drop, so entities can re-query state (the device only pushes on change).
        """
        self._on_message = on_message
        if on_connection_lost is not None:
            self._on_connection_lost = on_connection_lost
        if on_connection_restored is not None:
            self._on_connection_restored = on_connection_restored

    @property
    def connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    async def connect(self) -> None:
        # serialx.open_serial_connection mirrors asyncio.open_connection and
        # returns the same (StreamReader, StreamWriter) pair, dispatching on
        # the URL scheme. baudrate is required by serialx for every scheme.
        # The lock serializes the lazy reconnect in send() against the
        # supervisor's reconnect loop so only one transport is ever opened.
        async with self._connect_lock:
            if self.connected:
                return
            self._reader, self._writer = await asyncio.wait_for(
                serialx.open_serial_connection(url=self.url, baudrate=self.baudrate),
                timeout=CONNECT_TIMEOUT,
            )
            _LOGGER.debug("Connected to %s", self.display_url)

    async def start(self) -> None:
        """Connect and begin listening for unsolicited messages."""
        self._running = True
        self._stopped = False
        self._traffic_t0 = time.monotonic()
        await self.connect()
        self._listen_task = asyncio.create_task(self._supervise())
        self._query_task = asyncio.create_task(self._drain_queries())

    async def stop(self) -> None:
        """Disconnect and stop the listener."""
        self._running = False
        self._stopped = True
        self._clear_queries()
        for task in (self._listen_task, self._query_task, self._power_up_task):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        if self._writer:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except CONNECTION_ERRORS as err:
                # Teardown is best-effort: wait_closed() re-raises whatever
                # closed the transport (e.g. "socket closed by peer" when a
                # single-client serial gateway drops us). Not a failure to act on.
                _LOGGER.debug("Ignoring error closing %s: %s", self.display_url, err)
            self._writer = None
            self._reader = None

    async def send(self, command: str) -> None:
        """Send a command. Responses arrive via on_message callback."""
        async with self._lock:
            if not self.connected:
                if self._stopped:
                    raise ConnectionError(f"{self.display_url}: client is stopped")
                await self.connect()
            self._writer.write((command + "\n").encode())
            await self._writer.drain()
            self.last_command = command
            self._record(">", command)
            _LOGGER.debug("Sent: %s", command)

    def _record(self, direction: str, line: str) -> None:
        """Keep a protocol line for diagnostics, as "<seconds since start> <dir> <line>"."""
        t0 = self._traffic_t0 if self._traffic_t0 is not None else time.monotonic()
        entry = f"{time.monotonic() - t0:9.3f} {direction} {line}"
        if len(self._traffic_startup) < TRAFFIC_STARTUP_LINES:
            self._traffic_startup.append(entry)
        else:
            self._traffic_recent.append(entry)

    def traffic(self) -> dict[str, list[str]]:
        """Recorded protocol lines: ">" sent, "<" received."""
        return {"startup": list(self._traffic_startup), "recent": list(self._traffic_recent)}

    async def query_one(
        self,
        command: str,
        prefix: str = "",
        *,
        match: Callable[[str], bool] | None = None,
        timeout: float = 3.0,
    ) -> str | None:
        """Send a command and return the first response that matches.

        By default a response matches when it starts with `prefix`. Pass an
        explicit `match` predicate for finer control — e.g. probing device
        identity, where no fixed prefix exists and an unsolicited push must not
        be mistaken for the reply.
        """
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[str] = loop.create_future()
        matcher = match if match is not None else (lambda msg: msg.startswith(prefix))
        entry = (matcher, fut)
        self._pending_queries.append(entry)
        try:
            await self.send(command)
            return await asyncio.wait_for(asyncio.shield(fut), timeout=timeout)
        except TimeoutError:
            return None
        finally:
            if entry in self._pending_queries:
                self._pending_queries.remove(entry)

    def request_query(self, command: str) -> None:
        """Enqueue a state query to be sent paced (one per QUERY_INTERVAL).

        Entities use this for startup / power-on re-queries so a burst of them
        doesn't overflow the device's 64-byte incoming buffer. Replies still
        arrive via on_message like any other query, and reach every entity, so
        a command already waiting in the queue isn't queued again.
        """
        if command in self._queued:
            return
        self._queued.add(command)
        self._query_queue.put_nowait(command)

    def _clear_queries(self) -> None:
        """Drop queued queries: after a drop, entities queue their own again on
        reconnect, so anything left from before would only double the burst."""
        while not self._query_queue.empty():
            self._query_queue.get_nowait()
            self._query_queue.task_done()
        self._queued.clear()

    async def wait_ready(self) -> None:
        """Wait out a power-up hold, if one is under way (see POWER_UP_SETTLE)."""
        await self._ready.wait()

    def _track_power(self, message: str) -> None:
        """Note zone power from a received line; start the power-up gate when a
        zone known to be off turns on.

        Runs before entities see the line, so the queries they queue in reply
        to the power-on already wait at the gate.
        """
        if m := _ZONE_POWER.fullmatch(message):
            zone = int(m.group(1))
            on = m.group(2) == "1"
            if on and self._zone_power.get(zone) is False:
                self._start_power_up(zone)
            self._zone_power[zone] = on
        elif message == "Unit Off":
            self._zone_power = dict.fromkeys(ZONE_OFF_TEXT, False)
        else:
            for zone, text in ZONE_OFF_TEXT.items():
                if message == text:
                    self._zone_power[zone] = False

    def _start_power_up(self, zone: int) -> None:
        if self._power_up_task is not None and not self._power_up_task.done():
            return
        self._ready.clear()
        self._power_up_task = asyncio.get_running_loop().create_task(self._await_power_up(zone))

    async def _await_power_up(self, zone: int) -> None:
        """Hold queries until the unit answers again after a zone power-on."""
        try:
            await asyncio.sleep(POWER_UP_SETTLE)
            # P{z}Q? (processing-mode text): an answer no entity re-queries on,
            # unlike P{z}P1, which every entity takes as a power-on.
            answers = (f"P{zone}Q", ZONE_OFF_TEXT[zone], "Unit Off")
            start = time.monotonic()
            reply = await self.query_one(
                f"P{zone}Q?",
                match=lambda msg: msg.startswith(answers),
                timeout=POWER_UP_TIMEOUT,
            )
            if reply is None:
                _LOGGER.debug(
                    "Zone %s power-up: no answer in %ss; resuming queries", zone, POWER_UP_TIMEOUT
                )
            else:
                _LOGGER.debug(
                    "Zone %s power-up: unit answered after %.1f s", zone, time.monotonic() - start
                )
        except CONNECTION_ERRORS as err:
            _LOGGER.debug("Zone %s power-up probe failed: %s", zone, err)
        finally:
            self._ready.set()

    async def _drain_queries(self) -> None:
        """Send queued state queries one at a time, paced for the device buffer,
        holding them while the unit powers up."""
        while True:
            command = await self._query_queue.get()
            await self._ready.wait()
            self._queued.discard(command)
            try:
                await self.send(command)
            except Exception as err:  # noqa: BLE001 — one bad query must not stop the pump
                _LOGGER.debug("Paced query %r failed: %s", command, err)
            finally:
                self._query_queue.task_done()
            await asyncio.sleep(QUERY_INTERVAL)

    async def _supervise(self) -> None:
        """Run the read loop, reconnecting after drops until stopped."""
        while self._running:
            await self._listen()  # returns on disconnect (fires on_connection_lost)
            if not self._running:
                break
            self._clear_queries()
            await self._reconnect()
            if self._running and self._on_connection_restored:
                self._on_connection_restored()

    async def _reconnect(self) -> None:
        """Retry connect() until it succeeds or we stop, backing off from
        RECONNECT_DELAY to RECONNECT_MAX_DELAY.

        The router already logs the drop, so only the first failed attempt is a
        warning; the rest are debug, and success is logged once.
        """
        # Tear down the dead transport so `connected` reports False and a fresh
        # connection is actually opened (a half-open socket can still look open).
        if self._writer is not None:
            self._writer.close()
            self._writer = None
            self._reader = None
        delay = RECONNECT_DELAY
        attempt = 0
        key_reported = False
        while self._running:
            try:
                await self.connect()
                _LOGGER.info("Reconnected to %s", self.display_url)
                return
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                attempt += 1
                log = _LOGGER.warning if attempt == 1 else _LOGGER.debug
                log(
                    "Reconnect to %s failed (attempt %d): %s; retrying in %ds",
                    self.display_url, attempt, err, delay,
                )
                if not key_reported and self.on_key_rejected and is_key_error(err):
                    key_reported = True
                    self.on_key_rejected()
                await asyncio.sleep(delay)
                delay = min(delay * 2, RECONNECT_MAX_DELAY)

    async def _listen(self) -> None:
        """Read lines from the socket and dispatch until the connection drops."""
        while self._running:
            try:
                line = await self._reader.readline()
                if not line:
                    # Connection closed by remote
                    _LOGGER.warning("Connection closed by %s", self.display_url)
                    break
                # Line noise (a power cycle, a loose connector) can put a byte
                # that isn't valid UTF-8 on the wire. Replace it rather than let
                # UnicodeDecodeError drop the whole connection.
                message = line.decode("utf-8", errors="replace").strip()
                if message:
                    _LOGGER.debug("Received: %s", message)
                    self._record("<", message)
                    for matcher, fut in list(self._pending_queries):
                        if not fut.done() and matcher(message):
                            fut.set_result(message)
                    self._track_power(message)
                    self._on_message(message)
            except asyncio.CancelledError:
                # Propagate so the supervisor task actually dies when cancelled
                # (e.g. on HA shutdown, which cancels the task without setting
                # _running=False). Swallowing it left _supervise reconnecting
                # forever — an unkillable task that segfaulted at interpreter
                # teardown while still holding the socket transport.
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Error reading from %s: %s", self.display_url, err)
                break

        if self._running and self._on_connection_lost:
            self._on_connection_lost()
