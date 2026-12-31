# Anthem A/V Gen1 Serial

<!-- ha-marketplace:exclude-start -->
<img src="custom_components/anthemav_serial/brand/logo.png" alt="Anthem" width="200">

[![HACS Default](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://hacs.xyz)
[![Home Assistant 2025.2+](https://img.shields.io/badge/Home%20Assistant-2025.2%2B-blue.svg)](https://www.home-assistant.io)
[![Release](https://img.shields.io/github/v/release/eklundjon/ha-anthemav-serial)](https://github.com/eklundjon/ha-anthemav-serial/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
<!-- ha-marketplace:exclude-end -->

A Home Assistant integration for Anthem processors and receivers that speak Anthem's first-generation (Gen1) RS-232 protocol: the AVM 20/30/40/50/50v, Statement D1/D2/D2v, and (probably) the MRX x00 receivers. It controls each zone's power, volume, mute, source and sound mode, plus the tuner, headphone output, level and tone trims, and a few processor settings. State is pushed by the device, so nothing polls.

Newer Anthem models (AVM 60, MRX x10 and later) talk over IP and are covered by Home Assistant's built-in [Anthem A/V Receivers](https://www.home-assistant.io/integrations/anthemav/) integration instead.

**You need:**

- Home Assistant **2025.2** or later.
- A way to reach the RS-232 port, any one of:
  - a network serial gateway that exposes the port as a raw TCP socket (e.g. Global Cache iTach IP2SL, Waveshare serial servers),
  - an RFC 2217 serial server,
  - an ESPHome device running `serial_proxy` (Home Assistant 2026.5 or later),
  - a USB/serial adapter on the Home Assistant host.
- The port's serial settings on the gateway or adapter: **9600 baud, 8N1** for AVM and Statement models. MRX x00 receivers appear to use 115200 (see [Supported hardware](#supported-hardware)).

> **Already using [rsnodgrass/hass-anthemav-serial](https://github.com/rsnodgrass/hass-anthemav-serial)?** It installs to the same `anthemav_serial` domain, so only one of the two can be installed. Remove it first, including its entry under Settings → Devices & services. An entry it leaves behind can't be converted; this integration raises a Repairs item asking you to delete it.

## Supported hardware

**Verified:**

| Model | Firmware | Tested by | Connection |
|---|---|---|---|
| AVM 50v | v3.09 (build Aug 21 2012) | @eklundjon, through 0.5.0 (November 2026) | TCP serial gateway |

**Expected to work, not yet tested:**

| Model | Why |
|---|---|
| AVM 20, AVM 30, AVM 40, AVM 50, Statement D1, Statement D2/D2v | Covered by the same Anthem RS-232 command reference this integration is built from ([docs/protocol_analysis.md](https://github.com/eklundjon/ha-anthemav-serial/blob/main/docs/protocol_analysis.md)). The reference notes some features are missing on the AVM 20, AVM 30 and D1, mostly video. |
| MRX 300, MRX 500, MRX 700 | Anthem documents these separately, but [gwendalg/anthem-serial](https://github.com/gwendalg/anthem-serial) drives them with the same Gen1 commands at **115200 baud** with XON/XOFF. Basic zone control will probably work; the extras (tuner, trims, Zone 3) are unknown. |

If you try one of these, a [device support report](https://github.com/eklundjon/ha-anthemav-serial/issues/new?template=device_support.yml) is how it moves to the verified table, whether it works or not. Attach a diagnostics download: it carries the device's identity and how it answered every query at startup, which is usually enough to fix problems without the hardware.

<!-- ha-marketplace:exclude-start -->
## Installation

### Marketplace or HACS

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=eklundjon&repository=ha-anthemav-serial&category=integration)

The button opens this repository in Home Assistant's Marketplace (2026.11 and later) or in HACS (earlier versions). It's in the default catalog, so searching there for **Anthem A/V Gen1 Serial** finds it too. Then download it.

- On 2026.11 and later, a first install needs no restart. If an update does, the Marketplace raises a Repairs item.
- With HACS on earlier versions, restart Home Assistant after downloading.

### Manual

Copy `custom_components/anthemav_serial` from the [latest release](https://github.com/eklundjon/ha-anthemav-serial/releases) into your configuration's `custom_components/` directory, then restart Home Assistant.
<!-- ha-marketplace:exclude-end -->

## Configuration

1. Settings → Devices & services → **Add integration** → **Anthem A/V Gen1 Serial**.
2. Pick how Home Assistant reaches the RS-232 port, and fill in that connection's fields.
3. Home Assistant connects, reads the model and firmware, and adds the device. If it can't connect, the form says so and nothing is added.

| Connection | Fields | Use for |
|---|---|---|
| **Network socket** | Host, port | Raw-TCP serial gateways (iTach, Waveshare, ...) |
| **RFC 2217** | Host, port | RFC 2217 (Telnet serial) servers |
| **ESPHome** | Host, port (6053), encryption key | An ESPHome `serial_proxy`. Offered only on Home Assistant 2026.5 or later, which ships the ESPHome library it needs. Leave the key empty if the device's API isn't encrypted. |
| **Local serial** | Device path, baud rate | A USB/serial adapter on the Home Assistant host, e.g. `/dev/ttyUSB0` |

Only a local serial device asks for the baud rate. For the network choices, set it on the gateway.

To move to a different gateway or connection type later, use **Reconfigure** on the integration's entry. The device, its entities and their history stay, because the device's identity is an internal id rather than the connection address. Entries from 0.4.0 and earlier, which stored a host and port, convert to a `socket://` connection on their own.

If an ESPHome device's encryption key changes, Home Assistant asks for the new one: Settings → Devices & services shows the entry as needing attention, and entering the key there is all it takes.

## Entities

Entities hang off sub-devices of one processor device: **Main**, **Zone 2**, **Zone 3**, **Tuner** and **Headphone**. An unused zone or feature can be disabled as a whole from its device page.

Entities that reflect device state are unavailable until the device first reports. A zone's trims, its tone switch and the record output go unavailable again while the zone is off, because the device answers queries to an off zone with "Main Off" (or "Zone2 Off", ...) instead of a value. Some entities are disabled by default, marked below.

### Zones (media players)

Main, Zone 2 and Zone 3 are each a `media_player`: power, volume (set and step), mute, source, and sound mode (Main only).

Main also exposes the decoder and processing status as read-only attributes, for automations and templates. Zones 2 and 3 expose a subset.

| Attribute | Meaning |
|---|---|
| `decoder`, `decoder_flags`, `source_type` | Active decoder, input flags, signal type |
| `audio_fx`, `dolby_*_fx`, `dts_*_fx`, ... | Active listening and effect modes per signal type |
| `compression` | Dynamic-range compression |
| `tone_bypass` | Tone-control bypass |
| `processing_mode` | Processing-mode text |

### Tuner

The tuner is a `media_player` too. It's **on** while any zone has the tuner selected, and **idle** otherwise. The frequency shows as the media title (e.g. `FM 91.7 MHz`), and next/previous track seek stations.

To tune to a frequency, use `media_player.play_media` with the station as the content id: `FM 101.1`, `AM 1010`, or just the number. The tuner covers FM 87.5–107.9 MHz and AM 530–1710 kHz; anything else is refused rather than clamped.

```yaml
action: media_player.play_media
target:
  entity_id: media_player.avm_50v_tuner
data:
  media_content_type: channel
  media_content_id: FM 101.1
```

### Switches

| Switch | Device | Notes |
|---|---|---|
| Tone defeat | Main | On = tone controls bypassed |
| Headphone mute | Headphone | |
| Front panel lock | Processor | Disabled by default |
| Auto on/off timers | Processor | Master enable for the unit's timers. Disabled by default |
| Trigger 1 / 2 / 3 | Processor | Only with the trigger control [option](#options) on |

### Selects

| Select | Device | Notes |
|---|---|---|
| Tuner mode | Tuner | Stereo, Hi-blend, Mono |
| Compression | Main | Normal, Reduced, Night: dynamic-range compression for Dolby Digital. It can only be changed while Main is playing Dolby Digital; otherwise the action fails with a message |
| Front panel brightness | Processor | Off, Low, Medium, High |
| Record output | Processor | The record zone's source: an input, or Main. Disabled by default |

### Numbers (trims, in dB)

| Device | Numbers |
|---|---|
| Main | Bass, treble, balance; front, center, surround, back, sub and LFE level; per-channel bass, treble and balance (disabled by default) |
| Zone 2, Zone 3 | Bass, treble, balance |
| Headphone | Volume, bass, treble, balance |

Headphone trims stay available with every zone off: the headphone output doesn't depend on zone power.

### Remotes

Main, Zone 2 and Zone 3 each have a `remote` entity for remote-control cards, disabled by default because its on/off duplicates the zone's power. Send it commands with `remote.send_command`:

| Command | Action |
|---|---|
| `volume_up`, `volume_down` | One volume step (`num_repeats` for more) |
| `mute_toggle` | Toggle mute |
| `source_seek_up`, `source_seek_down` | Step through sources |
| `power_on`, `power_off` | Zone power |
| `bypass`, `enable` | Bypass or enable the tone controls |
| `sleep_off`, `sleep_30`, `sleep_60`, `sleep_90` | Sleep timer, in minutes |
| `source_<key>` | Select a source by its protocol key, e.g. `source_5` for DVD1 |
| `status` | Show the zone's status on the front panel: model, firmware, day and time |
| `menu`, `exit` | Open or close the setup menu (Main and Zone 2) |
| `up`, `down`, `left`, `right`, `select`, `back` | Navigate the setup menu, like the remote's buttons (Main and Zone 2) |
| `digit_0` … `digit_9` | Number keys, for entering values in the menu (Main and Zone 2) |
| `mode_up`, `mode_down` | MODE then up/down: step the listening mode for the format playing (Main) |
| `thx_up`, `thx_down` | THX then up/down (Main). Like the remote, these act on the format playing at the time, so `thx_down` isn't an exact undo if the format changed in between, and turning THX on can leave the tone controls bypassed |
| `video_menu`, `video_exit`, `video_up`, `video_down`, `video_left`, `video_right`, `video_select`, `video_back` | The video processor's on-screen menu, the remote's long press on 7 / VID PROC (Main; AVM 50, 50v and D2 only) |
| `follow_main` | COPY: the zone plays whatever Main plays (Zone 2 and 3) |

```yaml
action: remote.send_command
target:
  entity_id: remote.avm_50v_main
data:
  command: volume_up
  num_repeats: 3
```

Together with the media players and the trim, tone and select entities, these cover the buttons of the AVM 50v's remote in MAIN, Z2 and Z3 mode, so a dashboard card can stand in for it. Zone 3 has no on-screen display, so it has no menu commands. Anthem warns that a key's effect depends on where the menu is and on the firmware, so treat the menu commands as button presses, not as a way to script a particular setting.

### Front panel messages

Main and Zone 2 each have a `notify` entity that shows a message briefly on the front panel display (and on screen, if on-screen display is enabled), then the normal display returns. It's unavailable while its zone is off, since the unit won't show messages then.

The display has two lines of 20 characters. A title goes on line 1 and the message on line 2; without a title, the message's first two lines are used. Longer lines are cut to 20 characters, and characters the display can't show become `?`.

```yaml
action: notify.send_message
target:
  entity_id: notify.avm_50v_main_front_panel_message
data:
  title: Doorbell
  message: Front door
```

## How state updates

Nothing polls. The processor pushes power, source, volume and mute as they change, whether from Home Assistant, the front panel or the remote.

Everything else (trims, tone defeat, compression, the decoder attributes, the tuner station) is queried when the integration starts, when it reconnects, and when a zone turns on. A setting changed on the unit itself, in its setup menu say, may not show until one of those.

- Coming out of standby, the processor doesn't answer for about 13 seconds, so a zone that's just been turned on fills in its source, volume and the rest after that. Commands sent meanwhile still take effect (turning on, muting and picking a source in one go works); Home Assistant just shows the result once the processor answers again.
- Front panel brightness, panel lock and the triggers can't be queried at all. Home Assistant restores their last value after a restart instead (see [Known limitations](#known-limitations)).
- If the connection drops, every entity goes unavailable. The integration reconnects on its own, retrying after 5 seconds and backing off to once a minute, then queries everything again.

## Options

The integration's **Configure** dialog has:

- **Sources:** rename any of the 17 inputs to match your equipment, and hide the ones you don't use from source lists and voice assistants.
- **Volume limits per zone:** by default the full range, −95.5 dB to +31.5 dB, maps to Home Assistant's 0-100% slider. Narrow it per zone so the slider covers the range you actually use.
- **Clock format:** 12- or 24-hour front-panel clock. The first time you open the dialog it's read from the device.
- **Trigger control:** exposes the three 12 V trigger outputs as switches. This puts the triggers under RS-232 control and detaches them from their built-in condition table, so it's off by default. Turning it off hands them back.

## Actions

### `anthemav_serial.sync_time`

Sets the processor's clock (day, time and 12/24-hour format) to Home Assistant's current time. It takes no fields, uses each entry's clock-format option, and syncs every loaded Anthem. For example, once a day:

```yaml
automation:
  - alias: "Sync Anthem clock"
    triggers:
      - trigger: time
        at: "03:00:00"
    actions:
      - action: anthemav_serial.sync_time
```

## Examples

Show who's at the door, but only while Main is on (the front panel won't show messages otherwise):

```yaml
automation:
  - alias: "Doorbell on the Anthem"
    triggers:
      - trigger: state
        entity_id: binary_sensor.doorbell
        to: "on"
    conditions:
      - condition: state
        entity_id: media_player.avm_50v_main
        state: "on"
    actions:
      - action: notify.send_message
        target:
          entity_id: notify.avm_50v_main_front_panel_message
        data:
          title: Doorbell
          message: Front door
```

Turn Main on to the TV's input when the TV turns on. The source is the input's name, including any rename from [Options](#options):

```yaml
automation:
  - alias: "TV on, Anthem on"
    triggers:
      - trigger: state
        entity_id: media_player.living_room_tv
        from: "off"
    actions:
      - action: media_player.turn_on
        target:
          entity_id: media_player.avm_50v_main
      - action: media_player.select_source
        target:
          entity_id: media_player.avm_50v_main
        data:
          source: TV1
```

Night compression after 10 pm. Compression only changes while Main is playing Dolby Digital, so the condition checks the `decoder` attribute first:

```yaml
automation:
  - alias: "Late-night compression"
    triggers:
      - trigger: time
        at: "22:00:00"
    conditions:
      - condition: state
        entity_id: media_player.avm_50v_main
        attribute: decoder
        state: Dolby Digital
    actions:
      - action: select.select_option
        target:
          entity_id: select.avm_50v_main_compression
        data:
          option: Night
```

For a whole-house party, `follow_main` on Zone 2's remote makes it play whatever Main plays.

## Troubleshooting

- **Diagnostics:** Settings → Devices & services → Anthem A/V Gen1 Serial, then ⋮ on the entry → **Download diagnostics**. It holds the identity reply, the raw protocol traffic since connecting, and entity states, without the gateway address or ESPHome key.
- **Debug log:** the `Sent:` and `Received:` lines show the conversation with the device.

  ```yaml
  logger:
    logs:
      custom_components.anthemav_serial: debug
  ```

- **Bugs:** use the [bug report form](https://github.com/eklundjon/ha-anthemav-serial/issues/new?template=bug_report.yml) and attach the diagnostics file.

## Known limitations

- Zones 2 and 3 have fewer attributes and trims than Main. They're stereo downmix zones, so that's the hardware.
- Zone 2 and 3 volume moves in 1.25 dB steps; Main moves in 0.5 dB.
- Front panel brightness, panel lock and triggers can't be queried. Home Assistant restores their last value after a restart instead of reading it back.
- Gen1 reports no serial number, so the same unit added through two different connections (two gateways, say) isn't detected and creates two entries. Adding a connection another entry already uses is refused.

## Removing it

1. If the trigger control [option](#options) is on, turn it off first. That hands the triggers back to the processor; deleting the entry with it on leaves them under RS-232 control, cut off from their on/off conditions.
2. Settings → Devices & services → Anthem A/V Gen1 Serial, then ⋮ on the entry → **Delete**. That removes its devices and entities.
3. To remove the integration's files too, uninstall it from the Marketplace or HACS (or delete `custom_components/anthemav_serial`), then restart Home Assistant.

Settings stored on the processor (trims, compression, front panel brightness) stay as they are. Source names and the other options live in the entry and go with it.

## Related projects

- [Anthem A/V Receivers](https://www.home-assistant.io/integrations/anthemav/), built into Home Assistant: the IP-connected models (AVM 60, MRX x10 and later).
- [rsnodgrass/hass-anthemav-serial](https://github.com/rsnodgrass/hass-anthemav-serial): another Gen1 serial integration, built on the python-anthemav-serial library. It uses the same domain, so it can't be installed alongside this one (see the note at the top).
- [gwendalg/anthem-serial](https://github.com/gwendalg/anthem-serial): MRX x00 over a local serial port, under its own `anthem_serial` domain.

## Contributing

Bug reports, device reports and pull requests are welcome. Open an issue before anything larger than a small fix.

<!-- ha-marketplace:exclude-start -->
[docs/architecture.md](docs/architecture.md) covers how the integration is put together, and [docs/protocol_analysis.md](docs/protocol_analysis.md) the RS-232 commands and what's been confirmed on a real device. The `scripts/` probes talk to a live device. They take its address from `ANTHEM_HOST` and `ANTHEM_PORT`, and some change settings, so read one before running it.

```bash
uv venv --python 3.14 .venv-test
uv pip install --python .venv-test/bin/python -r requirements_ha_latest.txt -r requirements_test.txt
.venv-test/bin/ruff check .
.venv-test/bin/python -m pytest
```
<!-- ha-marketplace:exclude-end -->

## License

[MIT](https://github.com/eklundjon/ha-anthemav-serial/blob/main/LICENSE)
