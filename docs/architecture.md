# Architecture

How the `anthemav_serial` integration is put together, for contributors. For the
RS-232 command reference and what's been confirmed on the device, see
[protocol_analysis.md](protocol_analysis.md).

## Overview

```mermaid
flowchart TD
    device["Anthem device<br/>(RS-232)"]

    subgraph ha["Home Assistant"]
        client["AnthemClient<br/>client.py"]
        router["MessageRouter<br/>router.py"]
        msg(["message_signal"])
        conn(["connection_signal"])
        entities["Entities — each subscribes and self-filters<br/>media_player · remote · switch · select · number"]
    end

    device -->|"status / query replies"| client
    client -->|"commands / queries (serialx)"| device
    client -->|"on_message · on_connection_* (set_handlers)"| router
    router -->|"dispatch()"| msg
    router -->|"connection_lost / restored"| conn
    msg -->|"async_dispatcher_send"| entities
    conn -->|"async_dispatcher_send"| entities
    entities -->|"send() / request_query()"| client
```

One config entry ↔ one device ↔ one `AnthemClient`. The client owns the
transport; a single `MessageRouter` is the client's message/connection handler
and simply **broadcasts** to dispatcher signals; every entity subscribes and
picks out what it cares about.

## Components

### `AnthemClient` (client.py)

Owns the serial/TCP transport via [serialx](https://pypi.org/project/serialx/)
(dispatches on the URL scheme: `socket://`, `rfc2217://`, `esphome://`, or a
device path).

- **Lifecycle:** `start()` connects and launches two background tasks —
  `_supervise` (read loop + reconnect, waiting 5 s and doubling to a 60 s cap)
  and `_drain_queries` (the paced query pump). `stop()` cancels both and closes
  the transport; after that `send()` refuses to reopen it.
- **Logging:** everything logs `display_url`, which hides an `esphome://` URL's
  `?key=`. Only `connect()` uses the real URL.
- **Reading:** `_listen` reads a line at a time (bytes that aren't valid
  UTF-8 are replaced, so line noise doesn't drop the connection), resolves any pending
  `query_one` futures, and calls the message handler. It re-raises
  `CancelledError` so the task dies cleanly on shutdown.
- **Writing:** `send()` is serialized by a lock. `request_query()` enqueues a
  state query drained one per `QUERY_INTERVAL` — a burst of add-time / power-on
  re-queries then trickles out instead of overflowing the device's **64-byte
  incoming buffer**. A command already waiting in the queue isn't queued again
  (every entity sees every reply, so `TH?` from both the tuner and its mode
  select needs one send), and the queue is emptied on a drop and on `stop()`.
- **Callbacks:** `set_handlers(on_message, on_connection_lost, on_connection_restored)`.
- **Traffic capture:** every line sent and received is kept for diagnostics: the
  first 500 after `start()` (all the startup queries and how this model
  answered them), then a rolling window of the latest 200. `traffic()` returns
  both.

### `MessageRouter` (router.py)

Wired as the client's handler in `__init__.async_setup_entry` **before**
`client.start()` and before platforms are forwarded, so no entity's add-time
query reply is lost to a not-yet-wired handler. It is stateless:

- `dispatch(message)` → logs device error replies, then
  `async_dispatcher_send(message_signal, message)`.
- `connection_lost()` / `connection_restored()` → `async_dispatcher_send(connection_signal, False/True)`.

### Dispatcher signals (const.py)

- `message_signal(entry_id)` — carries every raw device message.
- `connection_signal(entry_id)` — carries connection state (`True` up / `False` down).

Using the dispatcher means the router doesn't need to know the entities, and
platforms set up in any order without dropping messages.

### Entities

Every entity, in `async_added_to_hass`, subscribes to **both** signals:

- **message_signal** → `_handle_message` / `_handle_dispatch`, which **self-filters**
  (e.g. a Zone 2 entity acts only on `P2…`; the headphone number on `H…`). The
  media_player zones and tuner do this too — the tuner even self-parses zone
  source messages (`P{z}S/X`) to know when it's on.
- **connection_signal** → `_handle_connection`: go **unavailable** on a drop,
  **re-query** on reconnect (the reply then re-establishes availability, e.g. a
  zone that's off answers with zone-off text).

Platforms:

| Platform | Entities |
|---|---|
| `media_player` | per-zone players (Main/Zone 2/Zone 3) + the Tuner |
| `remote` | per-zone `send_command` surface (disabled by default) |
| `switch` | tone defeat, headphone mute, panel lock, auto timers, triggers |
| `select` | tuner mode, brightness, record output |
| `number` | headphone + per-zone/Main bass/treble/balance/level trims |

### Device topology (device.py)

Entities are grouped into sub-devices hanging off a processor parent:
**Processor**, **Main**, **Zone 2**, **Zone 3**, **Tuner**, **Headphone**. A
user can disable an unused zone/feature as a whole.

The link is `via_device_id`, the processor's registry id (kept on
`entry.runtime_data`), wherever Home Assistant accepts it in an entity's device
info (2026.8+). On older versions it's `via_device`, the processor's identifier.
`via_device` logs a deprecation warning from 2026.9 and is removed in 2027.8,
but it's the only option on the 2025.2 minimum.

## Lifecycle / message flow

**Startup** (`async_setup_entry`): create `AnthemClient` → create `MessageRouter`
→ `set_handlers` → `start()` (connect + read loop) → re-read the identity (`?`)
→ register the processor device → set `entry.runtime_data` (`AnthemRuntimeData`
in runtime.py: the client and the processor's registry id) →
`async_forward_entry_setups`. Each entity subscribes and issues its initial
query; replies arrive via the router broadcast. Anything outside the platforms
that needs the client (the options flow, `sync_time`) takes it from a loaded
entry only, so a retrying or disabled entry has none.

The identity re-read updates the stored model and firmware when they differ,
so the device info follows a firmware update and a model stored with junk in
front of it gets repaired (see `parse_identity` in const.py). The title follows
only if it still equals the old model. It runs before the update listener is
registered, so it doesn't trigger a reload.

The processor device is registered explicitly, before the platforms: sub-devices
link to it, and the device registry resolves that link only when each child is
created, never afterwards. Registering it also yields the registry id that
`via_device_id` needs.

**Runtime:** the device pushes a status message on any change → `router.dispatch`
→ broadcast → the interested entity updates. State is push-driven; no polling.

**Outage:** the read loop detects the drop → `on_connection_lost` → router
broadcasts `connection_signal(False)` → all entities go unavailable, while
`_supervise` retries with backoff. On success → `on_connection_restored` →
`connection_signal(True)` → entities re-query and repopulate. Queries still
queued from before the drop are discarded, since the re-queries replace them.

## State conventions

- **Queryable** entities start unavailable until the first reply, and after a
  reconnect wait for it again. The remotes are the exception: their commands
  work whatever the zone's state, so they follow the connection only.
- **Zone-power-tracked** entities (zone media_players, tone defeat, record
  output, Main/zone trims) go unavailable while their zone is off — the device
  answers a query for an off zone with zone-off text (`Main Off`, …).
- **Write-only** controls (front-panel brightness, panel lock, triggers) have no
  device query, so they use `RestoreEntity` to restore their last value across
  restarts rather than coming up unknown.
- **Actions** send through `AnthemEntity._async_send`, so a lost connection
  fails the action with a `HomeAssistantError` instead of a raw `OSError`. Bad
  input (an unknown source, sound mode or remote command) is a
  `ServiceValidationError`, raised before anything is sent. Messages are
  translated (`exceptions` in en.json), as are entity names.

## Config flow & options (config_flow.py)

The user picks a connection type (network socket / RFC 2217 / ESPHome / local
serial); the entry stores a serialx URL + baud. Reconfigure swaps the connection
while preserving a stable internal `id` (there's no hardware serial number), so
device + history survive. Options cover source rename/hide, per-zone volume
limits, clock format, and the opt-in trigger control.

Before probing, the flow refuses a connection another entry already uses: the
same host and port under any network scheme (the ESPHome key doesn't count), or
the same device path. Checking first matters because the other entry holds the
connection, so a single-client gateway would just refuse the probe. The probe
then sends `?`, and a port that opens but never answers is an error rather than
an entry: a Gen1 unit answers `?` in standby too, so silence means a wrong
port, wrong baud rate, or no Anthem.

Reconfiguring onto the connection the entry already holds (a new ESPHome key,
or a new baud rate on the same serial port) unloads the entry for the probe,
since a single-client gateway or a serial port would refuse a second opener. A
failed probe sets the entry back up on its old settings.

## Diagnostics (diagnostics.py)

The config entry's diagnostics are aimed at supporting a model nobody here has:
the entry and options (gateway URL, device id and title redacted; the id can be
`host:port` on migrated entries), the transport scheme and connection state, a
live identity reply, every entity's state, and the client's traffic capture.

## Services

`sync_time` is registered once in `async_setup` (domain-wide, not per entry). It
broadcasts: syncs every loaded entry to HA's current time, each using its own
clock-format option, and errors if none are loaded. An unreachable processor
doesn't stop the others; the action syncs the rest, then fails naming it.

## Testing

Unit tests run without hardware against a mocked `AnthemClient`
(`tests/conftest.py`): the router (`test_message_router.py`), each platform, the
connection outage/reconnect path (`test_connection.py`), and the client itself
(`test_client.py`). `test_query_pacing.py` sets up against a fake device
instead, through the real client and its query queue, to see what actually goes
out on the wire. CI runs the shared workflows from
[eklundjon/ha-workflows](https://github.com/eklundjon/ha-workflows): ruff over
the whole repo, then the suite on the declared minimum (HA 2025.2) and the
latest (`requirements_ha_latest.txt`), with a coverage gate. hassfest and HACS
validate separately. The `scripts/probe_*.py` tools talk to a real device to
confirm protocol behavior; they take its address from `ANTHEM_HOST` and
`ANTHEM_PORT`.
