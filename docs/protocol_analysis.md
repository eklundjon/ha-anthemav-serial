# Anthem Gen1 RS-232 — Protocol Analysis by Sub-Device

Derived from the vendor command reference
([Anthem 3-zone AVP - RS-232.csv](Anthem%203-zone%20AVP%20-%20RS-232.csv), dated
21-Jan-09) cross-referenced against what this project has **experimentally
confirmed** on a live AVM 50v via the `scripts/probe_*.py` tools and live
unsolicited-message monitoring.

## Legend

**Query** — a `?` form exists that returns the current value.
**Write-only** — settable but not queryable (HA must be the source of truth).
**Push** — the device emits an *unsolicited* status message when the value changes
at the front panel / IR remote (no query needed).

**Confirmed** column:
- **Exp** — experimentally verified on the device this project (probe or live monitor).
- **Impl** — implemented + unit-tested in the integration (implies it works on-device).
- **Doc** — only from the vendor CSV; not yet exercised.

Push notes: the device is "report-on-change" for the live zone controls
(power/source/volume/mute), confirmed by monitoring while changing inputs. For
config-style settings the integration *queries on add* rather than relying on a
push, because a push was never confirmed for them — so "Push: ?" below means
"not confirmed, treated as query-driven."

---

## Global device facts (confirmed)

- **No hardware serial number.** `?` returns only model, firmware version and
  build date, e.g. `AVM 50v v3.09 Aug 21 2012-12:07:09` — no unit-unique id.
  (Exp)
- **Standby still answers.** With every zone off, `?` returns the identity,
  `P{z}P?` returns `P{z}P0`, and `TH?`, `TT?`, `STE?` and `H?` return their
  values. So the config flow treats a silent port as "no Anthem here", and those
  entities can wait for their first reply. (Exp 2026-11-30, AVM 50v)
- **Identity replies can arrive with junk in front.** A reconfigure probe on a
  second connection, while the entry's own client was still querying through a
  gateway that accepts two clients, once read `P1A7AVM 50v v3.09 ...`: a `P1A`
  status reply run into the identity line. The integration cuts non-blank junk
  glued in front of a known model family and re-reads `?` at every setup. (Exp)
- **64-byte incoming buffer** (note 10). Long/parallel queries overflow it; the
  integration staggers and batches per-zone queries. (Doc + Impl)
- **Power-up hold.** Coming out of standby, the unit stops answering for ~13 s,
  starting 0.1-0.3 s after `P{z}P1` (any zone: Main, Zone 2 and Zone 3 all did).
  Queries sent meanwhile queue up and come back in one burst at the end, but
  past roughly 190 bytes they're mangled (one `Invalid Command`) or dropped:
  with no gate, every Main power-on lost the last six extra-attribute queries
  (`EMP` through `EN`). As the hold ends the unit sends its own status (`P1C`,
  `P1TE`, `TH`, the `P1E*` set, `P1D`, `P1A`). Commands still act during the
  hold, only their echo waits: `P1M1` and `P1S6` sent within a second of
  `P1P1` both took, and `P1S6` was echoed as the hold ended. Not every power-on
  holds: Zone 2 with Main already on never did, and neither did one Main
  power-on a few seconds after Zone 2 went off. The trigger is unclear. The integration waits
  1 s after a zone turns on, sends `P{z}Q?` and holds its queries until that's
  answered (20 s at most). (Exp 2026-12-04, AVM 50v,
  `scripts/probe_powerup.py`; Impl)
- **Zone-off text** (notes 4–7): a command/query to a powered-off path returns
  `Main Off` / `Zone2 Off` / `Zone3 Off` (Rec → `Main Off`), or `Unit Off` when
  no zone is on — *instead of* the normal reply. (Exp: `P1TE?`, `P4S?`,
  `P{z}B?/T?/L?` trims)
- **Terminators:** commands end in `<lf>` (0x0a) or `;`. Replies end in `<lf>`. (Impl)
- **Errors:** `Invalid Command`, `Parameter Out-of-range`; out-of-range *levels*
  clamp silently to min/max (note 1). (Exp: `FP?` → `Parameter Out-of-range`)
- **Simulcast:** source queries can answer `P{z}X{audio}{video}` instead of
  `P{z}S{x}`; the integration tracks the audio char. Note the order: replies are
  audio-first (reference L111), while the *set* command `P{z}X{video}{audio}`
  is video-first. (Doc + Impl for Rec `P4X`)

---

## Processor (parent device — global / system settings)

| Command(s) | Function | Query | Write-only | Push | Confirmed |
|---|---|---|---|---|---|
| `FP` | Front-panel display brightness (Off/Lo/Med/Hi) | **No** (`FP?`→`Parameter Out-of-range`) | **Yes** | No | **Exp** (write-only verified; persists across power cycles) |
| `FPL` | Front-panel lock (resets Off on power-off) | No | Yes (state-trackable: only clears via our cmd or power-off, which we observe) | No | **Impl** |
| `STE` / `STE?` | Master enable: all auto on/off timers | **Yes** | No | ? | **Impl** |
| `StE` | Triggers global mode (0=off,1=auto,2=RS-232) — **case-distinct from `STE`** | No | Yes | No | **Impl** (must be `2` for `t{n}T` to drive outputs) |
| `t1T`/`t2T`/`t3T` | 12V trigger outputs | No | Yes | No | **Impl** (outputs reset off on power-up → re-applied) |
| `St{n}S`/`St{n}C` | Trigger condition table (path/source) | No | Yes | No | Doc |
| `STF`/`STF?` | Clock format (12/24 hr) | **Yes** | No | ? | **Impl** (queried in options flow) |
| `STC`/`STC?`, `STD`/`STD?` | Current time / day-of-week | **Yes** | No | ? | **Exp** (set by `sync_time`: `STF0;STD2;STC08:55PM` read back as `STF0`, `STD2`, `STC 8:55PM`, so the reply space-pads the hour) |
| `SN` | **Rename a source** | **Destructive** — see note | Yes | No | **Exp** (querying `SN…?` *renames* the input; never probe live) |
| `SVM` | **Master** mute attenuation, all zones+HP (0–30 dB) | No | Yes | No | Doc |
| `SSB`/`SSB?`, `SSF`/`SSF?`, `SST`/`SST?` | Serial baud / flow / Tx status | **Yes** | No | No | Doc (don't change baud over the live link) |
| `Sf SU/LU/SI/LI/LF/SC/P` | Save / restore / factory-reset settings | — (actions) | Yes | No | Doc |
| `SC*` / `SU*` | Per-source input setup (video in, digital in, EQ, room-EQ, Dolby Vol…) | some `?` | mostly | No | Doc (config-time, keyed by setup slot not runtime) |
| `SHP` | Headphone mutes main speakers | No | Yes | No | Doc |
| `SD*`, `SI*` | Digital-out routing, IR-receiver enable | some | mostly | No | Doc |
| `?` | Identity (model, version, build date) | **Yes** | — | No | **Exp** |

> **`SN` warning:** the `?` form of `SN` is *not* a read — it writes a rename
> using `?` as the name. Confirmed destructively on the live device: a probe of
> `SN0?`…`SNj?` renamed every input to `?`, and they had to be restored from the
> front panel. Only send `?` forms the reference documents as queries.

---

## Main zone

| Command(s) | Function | Query | Write-only | Push | Confirmed |
|---|---|---|---|---|---|
| `P1P` / `P1P?` | Power | **Yes** | No | **Yes** | **Impl/Exp** |
| `P1S` / `P1S?` (`P1X` simulcast) | Source select | **Yes** | No | **Yes** | **Impl/Exp** |
| `P1VM` / `P1VM?` (`P1VMU/D`) | Master volume (MainMaxVol…−95.5 dB / 0.5) | **Yes** | No | **Yes** | **Impl/Exp** |
| `P1M` / `P1MT` | Mute / mute-toggle (state in `P1?`) | via `P1?` | No | **Yes** | **Impl/Exp** (with Main off, `P1M1` answers `Main Off`; `P1P1;P1M1` powers on muted, `P1M1` echoed 40 ms after `P1P1`) |
| `P1SS` | Source seek up/down | — (momentary) | — | — | **Impl** (remote cmd) |
| `P1TE` / `P1TE?` | Tone controls (0=bypassed,1=enabled) | **Yes** | No | ? | **Impl** ("Main Off" when zone off — Exp) |
| `P1E…` / `P1E?` (+ EF/EE/ES/EU/ET/EW/EX/EY/ED/EB/EC/EM*/ER/EN) | Surround / processing mode per signal type | **Yes** | No | (on source change) | **Impl** (set `P1E{src}{mode}` — Exp; read as attrs) |
| `P1C` / `P1C?` | Dynamic-range compression (Dolby Digital only, per the reference) | **Yes** | No | heartbeat (`P1C0` repeats) | **Exp** (read as attr). `P1C?` → `P1C0` with Main on, `Main Off` with it off. Settable **only while decoding Dolby Digital**: with Main on SAT1 and no signal (`P1D70`), `P1C0`, `P1C1` and `P1C2` all answered `Parameter Out-of-range` (2026-11-30); while playing Dolby Digital (`P1D21`, `P1Q5.1`) each was accepted and **echoed** (`P1C1` → `P1C1`), and `P1C?` agreed (2026-12-01) |
| `P1VF/VC/VR/VB/VS/VL` + `?` | Per-channel **level** trims (front/ctr/surr/back ±10, sub +20−30, LFE +0−10) — **per current source** | **Yes** | No | **Yes** | **Impl/Exp** (number entities; **pushed** in the power-on/source-change flood; no-signal reply `P1VF +0.0` has a space) |
| `P1BM` + `BF/BC/BR/BB` | Bass: master + per-channel (±12 / 0.5) | **Yes** | No | ? | **Impl/Exp** (master `P1BM+12.0`; per-channel disabled-by-default) |
| `P1TM` + `TF/TC/TR/TB` | Treble: master + per-channel (±12 / 0.5) | **Yes** | No | ? | **Impl/Exp** |
| `P1LM` + `LF/LR/LB` | Balance: master + per-channel (±10 / 0.5) | **Yes** | No | ? | **Impl/Exp** |
| `P1D?/P1DF?/P1DS?/P1A?/P1AD?` | Decoder / signal / AC3 status (read-only) | **Yes** | (read-only) | (on signal change) | Impl (attrs) |
| `P1Q?` | Processing-mode text (LCD lower line) | **Yes** | (read-only) | ? | Impl (attr) |
| `P1Z` | Sleep timer (Off/30/60/90) | **No** | **Yes** | No | **Exp** (set works; with Main on, `P1Z?`, `P1Z1` and `P1Z0` each answer only a blank line: no query, no echo. 2026-11-30) |
| `SV1O` / `SV1M` | Power-up volume / max volume (MainMaxVol) | per-cmd `?` | No | ? | Doc |
| `SZ*` | Speaker / bass-management config (sizes, crossovers, sub) — Main only | `a?` form | — | No | Doc |
| `SP*` | Listener-position distances, lip-sync `SPG` — Main only | some `?` | — | No | Doc |
| `SL*` | Speaker level calibration / Dolby level — Main only | `a?` form | — | No | Doc |
| `SA1*` | Auto-on/off timer schedule (2 timers: wake/off time, source, level) | No | Yes | No | Doc |
| `SO1*` | On-screen display config (Main OSD) | No | Yes | No | Doc |
| `SW*`, `SEQ`, `STV` | Sub room-resonance filter, center EQ, TV size | some `?` | mostly | No | Doc |
| `P1?` | Combined status `P1S{x}V{vol}M{m}D{u}E{v}` | **Yes** | — | — | **Impl/Exp** (seen 2026-11-30 as two lines: `P1S7V-40.0M1D0`, then `E2`; zone entities ignore the bare `E2`, and the effect also arrives as `P1E…`) |
| `P1s` | Show status: model, firmware, day and time on the front panel (and OSD) | — (action) | Yes | No | **Exp** (no RS-232 reply) |
| `P1z{x}{text}` | Message on front-panel LCD (and OSD) line x=1,2 | — (action) | Yes | No | **Exp**: no reply; shown briefly, then the home screen returns. The LCD shows **20** characters; up to 21 are accepted, 22+ answer `Invalid Command` and show nothing. With Main off it answers `Main Off` |
| `P1U{key}` | Setup menu, one key per command: `o` open, `q` quit, `u`/`d`/`l`/`r`, `s` select, `e` back, `0`-`9` | — (action) | Yes | No | **Exp**: `o` opens it (on "Video output"); `u`, `d`, `s`, `e` work but each answers **`Invalid Command`** anyway; `r` and `2` did nothing at the top level; `q` closes it and the unit re-sends Main's whole status (`P4S`, `P1S`, `P1E*`, `P1D`, levels), as `e` does when it leaves the menu |
| `P1G{key}` | Video processor menu (AVM 50, D2 only): `o` open, `q` quit, `u`/`d`/`l`/`r`, `s` select, `e` back; `f` colour bar | — (action) | Yes | No | **Exp** on the AVM 50v: `o` opens its high-resolution OSD menu (front panel: "Video menu active / see OSD"), `d` moves, `q` closes; no replies, no `Invalid Command`. `f` opened a brightness slider instead of colour bars (twice, HDMI input); the bars may be on the analog component outputs only (untested) |
| `P1EC{1\|0}` / `P1EB{1\|0}` | MODE / THX then up (1) or down (0), as on the remote | — (action) | Yes | Yes (`P1E…`) | **Exp**: the new mode is pushed (`P1Eg3`, `P1Q2.0+PLIIx Mus`). They act on the format playing at the time: THX up then down with the format changing 2.0 → 5.1 in between left THX on and changed `ET`, `E` and `EX` for the input |

---

## Zone 2 / Zone 3 (identical command shape, `P2*` / `P3*`)

| Command(s) | Function | Query | Write-only | Push | Confirmed |
|---|---|---|---|---|---|
| `P{z}P` / `P{z}P?` | Power | **Yes** | No | **Yes** | **Impl/Exp** |
| `P{z}S` / `P{z}S?` (`P{z}X`) | Source (`M`=follow main) | **Yes** | No | **Yes** | **Impl/Exp** |
| `P{z}V` / `P{z}V?` (`U/D`) | Volume (MaxVol…−62.5 dB / 1.25) | **Yes** | No | **Yes** | **Impl/Exp** |
| `P{z}M` / `P{z}MT` | Mute / toggle (state in `P{z}?`) | via `P{z}?` | No | **Yes** | **Impl/Exp** |
| `P{z}L` / `P{z}L?` | Balance (±12.5 / 1.25) | **Yes** | No | ? | **Impl/Exp** |
| `P{z}T` / `P{z}T?` | Treble (±14 / 2.0) | **Yes** | No | ? | **Impl/Exp** |
| `P{z}B` / `P{z}B?` | Bass (±14 / 2.0) | **Yes** | No | ? | **Impl/Exp** |
| `P{z}TE` / `P{z}TE?` | Tone controls | **Yes** | No | ? | **Impl** (exposed as remote bypass/enable cmd) |
| `P{z}SS` | Source seek | — | — | — | **Impl** (remote cmd) |
| `P{z}Z` | Sleep timer | **No** | **Yes** | No | Impl (remote cmd) |
| `SV{z}O`/`SV{z}M` (`SV{z}MF`) | Power-up / max volume (+ fix-at-power-up) | per-cmd `?` | No | ? | Doc |
| `SA{z}*` | Auto-on/off timer schedule (2 timers: wake/off, source, level) | No | Yes | No | Doc |
| `SO2*` | On-screen display config (**Zone 2 OSD only** — no Zone 3 OSD) | No | Yes | No | Doc |
| `P{z}?` | Combined status `P{z}S{x}V{vol}M{m}` | **Yes** | — | — | **Impl** |
| `P{z}Q?` | Processing-mode text (always `Stereo`) | **Yes** | — | — | Doc |

> Zones 2/3 have **single** bass/treble/balance (no per-channel), unlike Main.

> Confirmed (AVM 50v, 2026-11-30, Zone 2 powered on muted): **following Main**,
> `P2S?` answers `P2SM` and `P2?` answers `P2SMV-35.0M1`: the device reports
> `M`, not the source Main is playing. Setting `P2SM` is **not echoed**, unlike
> every other source (`P2S0` → `P2S0`), so the integration asks `P{z}S?`
> after selecting Main.
>
> Also seen: after `P2P1` the processor held its replies to the `P2B?`/`P2T?`/
> `P2L?` queries for **~13 s** (power-up), then sent them in a burst. `P2M1`
> right after `P2P1` was accepted at once, so a zone can be powered on muted.
> That's the power-up hold (see Global device facts); with Main already on,
> Zone 2 powers up without one.
>
> Zone 3 (2026-12-04, from standby): the same ~13 s hold; `P3M1` right after
> `P3P1` was accepted at once, `P3Q?` → `P3QStereo`, `P3TE?` → `P3TE0`. Neither
> zone has anything wired to its outputs on this bench, so these are protocol
> checks only.

---

## Tuner

> Note (CSV line 205): tuner commands work **regardless of main power**, but
> while main is off each reply gets an extra `Main Off` appended.
> Seen in standby (2026-11-30): `TH?` → `TH0`, then `Unit Off` as a separate
> line; `TT?` → `TFT 87.5` with nothing after it.
>
> Also in standby (2026-11-30): `TFT88.1`, `TFTU`, `TFTD`, `T+` and `TFP11` are
> accepted but **not echoed**: each answers only `Unit Off`, and `TT?` shows the
> result, so the integration has to query after a change. `T+` left the station
> where it was after 5 s (no station found, or seek doesn't run in standby).
> Preset queries answer with a space after the `=`: `TFS11= 87.5`, `TAS1= 530`,
> each followed by `Unit Off`. On this unit all 18 FM and 6 AM presets were at
> those defaults.
>
> With Main on (2026-12-01): station sets still aren't echoed. Out-of-range
> frequencies clamp silently: AM accepts **530-1710** kHz (`TAT520` → 530,
> `TAT1715` → 1710; the reference says 540-1600), FM 87.5-107.9 (`TFT87.4` →
> 87.5, `TFT108.0` → 107.9), and `TFT88.15` truncates to 88.1. `TT?` pads with
> a space below 1000 kHz / 100 MHz: `TAT 530`, `TAT1600`, `TFT 88.1`,
> `TFT107.9`.

| Command(s) | Function | Query | Write-only | Push | Confirmed |
|---|---|---|---|---|---|
| `TH` / `TH?` | Tuner mode (Stereo/Hi-blend/Mono) | **Yes** | No | ? | **Impl** |
| `TAT` / `TFT` (+ `U`/`D`) | Set AM/FM frequency, step up/down | via `TT?` | No | **No** (Main on or off) | **Impl/Exp** (`media_player.play_media`; asks `TT?` after) |
| `T+` / `T-` | Seek up / down | — | — | No (standby) | **Impl/Exp** (next/previous track; asks `TT?` 2 s and 6 s after) |
| `TT?` | Current station → `TAT{xxxx}` / `TFT{xxx.x}` | **Yes** | — | ? | **Impl** (queried on startup/reconnect) |
| `TAP` / `TFP` | Recall AM / FM-band preset | — | Yes | No (standby) | **Exp** (`TFP11` recalled FM1 preset 1) |
| `TAS`/`TASy?`, `TFS`/`TFSxy?` | Set / query station presets | **Yes** | No | No | **Exp** (queries; reply `TFSxy= zzz.z`). Set untested |

---

## Headphone (independent of zone power — confirmed)

| Command(s) | Function | Query | Write-only | Push | Confirmed |
|---|---|---|---|---|---|
| `HV` / `HV?` (`U`/`D`) | Volume (+10…−62.5 dB / 1.25) | **Yes** | No | ? | **Impl/Exp** |
| `HL` / `HL?` | Balance (±12.5 / 1.25) | **Yes** | No | ? | **Impl/Exp** |
| `HT` / `HT?` | Treble (±14 / 2.0) | **Yes** | No | ? | **Impl/Exp** |
| `HB` / `HB?` | Bass (±14 / 2.0) | **Yes** | No | ? | **Impl/Exp** |
| `HM` / `HMT` | Mute / mute-toggle | via `H?` | No | ? | **Impl** |
| `H?` | Combined status `HS{src}V{vol}M{mute}` | **Yes** | — | ? | **Impl/Exp** |
| `SVHO`/`SVHM` | Power-up / max volume | per-cmd `?` | No | ? | Doc |

> Confirmed (probe_headphone): all `H*?` return real values with **main off**;
> replies are uppercase, signed, one decimal (`HV-35.0`, `HL+0.0`). `Hb` is
> deprecated → use `HL`.

---

## Record output ("Zone 4" / Rec)

| Command(s) | Function | Query | Write-only | Push | Confirmed |
|---|---|---|---|---|---|
| `P4S` / `P4S?` (`P4X` simulcast) | Record source (`M`=follow main) | **Yes** | No | ? | **Impl/Exp** |

> Confirmed (probe_P4S): `P4S?` → `P4S{x}` while main on, **`Main Off` while main
> off** → the select is unavailable-when-off + re-queries on `P1P1`.

---

## Video processing (per-source, AVM 50 / D2 only)

A large `f*` family: scale mode `fa`, crop window `fW`/`fA`/`fE`/`fo`–`fr`,
through/extract geometry `fe`–`fw`, picture `fc/fb/fs/fh` (contrast/bright/sat/hue),
detail/noise `fd/fD/fn/fm`, color space `fS`, RGB `fR`, film mode `fF`, gamma
`fG/fX/fI`, frame-lock `fi`, ADC `fV/fT/fP`, chroma `fB/fC/fl`. Plus output config
`SG*` (resolution `SGR`/`SGA`, color space `SGS`, data format `SGD`, preferred
`SGP`).

| Aspect | Finding | Confirmed |
|---|---|---|
| Query form | lowercase `f{x}?{n}` per-source | **Exp** |
| Reply format | **lowercase-echoed** (`fa?2`→`fa21`), *not* the uppercase `Fany` the CSV documents | **Exp** |
| `SG*` replies | **uppercase** (`SGR1g`) | **Exp** |
| Push | **None** — query-only, no unsolicited updates → a live readout must poll | **Exp** |
| Timing | replies lag / interleave → match by prefix, not arrival order | **Exp** |
| `SCF{n}?` | returns `Parameter Out-of-range` — can't read active output config | **Exp** |
| Input resolution | not exposed (only output resolution + scaling) | **Exp** |

---

## Other Gen1 models

The vendor reference covers the AVM 20/30/40/50/50v and Statement D1/D2 line;
its notes call out features (mostly video) the AVM 20, AVM 30 and D1 lack. None
of those models has been tested here.

The MRX 300/500/700 receivers have their own Anthem RS-232 document (2011,
not in this repo). [gwendalg/anthem-serial](https://github.com/gwendalg/anthem-serial)
drives MRX x00 with the same Gen1 zone commands (`P1P?`, `P1?`,
`P1S{x}V{vol}M{m}`) over a local port at **115200 baud with XON/XOFF**, not the
AVM's 9600. So basic zone control very likely carries over; the tuner, trims,
Zone 3 and the processor settings are unconfirmed. A gateway in front of an MRX
has to be set to 115200.

---

## The factory remote (AVM 50v), checked 2026-12-01

The remote in MAIN mode, pressed while listening on RS-232:

- **Reported:** power, input changes (direct keys, NEXT/PREV, INPUT), MODE or THX followed by an arrow (`P1E…` when the change takes effect), tone bypass state, volume, mute. A THX round trip (off → THX Cinema → off) left the tone controls bypassed (`P1TE0`); `P1TE1` re-enabled them.
- **Silent:** MODE or THX alone (they only show the menu), the video menu (hold 7 / VID PROC), 8 / DISPLAY (brightness, write-only), LAST and CH+/CH− (no effect in MAIN mode).
- NEXT, PREV and INPUT all seek inputs, in the setup's order rather than numerically (`6` → `g` → `7` here). Repeated presses of a direct source key step through its group (DVD1 → DVD2 → …).
- The display wakes briefly on any IR command, then returns to its brightness setting.

## Unsolicited-push summary

**Confirmed push (report-on-change):** per-zone power, source, volume, mute — and
the decoder/effect status plus the Main per-channel **level** trims (`P1V*`) that
ride along on a source/signal change (the level trims are per current source).
Verified by monitoring the stream while changing inputs / on power-on
(`monitor_unsolicited.py`, `probe_trims.py`).

**Query-driven (push not confirmed):** tone, auto-timers, tuner mode, record
source, headphone levels, brightness (write-only), and everything under
"Processor config." The integration queries these on add and re-queries on the
relevant power-on, rather than assuming a push.

---

## Coverage: implemented vs. available

| Sub-device | Implemented today | Notable still-available |
|---|---|---|
| Main | power, source, volume, mute, seek, tone defeat, **all bass/treble/balance + per-channel level trims**, sound-mode, sleep (remote), read-only decoder/effect attrs | compression as a control |
| Zone 2/3 | power, source, volume, mute, seek, tone (remote), sleep (remote), **bass/treble/balance** | (per-channel n/a — zones are stereo) |
| Tuner | mode | station set/seek, presets, current-station readout |
| Headphone | volume, bass, treble, balance, mute | power-up/max volume, "mutes main" toggle |
| Processor | brightness, panel lock, auto-timers, record output, triggers (opt-in), time-sync service | auto-timer *schedules*, serial config, displays, save/restore button, speaker/room config |
| Video | none (read-only readout was scoped as a separate track) | full `f*` per-source readout (poll-only) |

**Next candidates:** compression as a Main control (queryable via `P1C?`, so it
can be a proper stateful entity), then tuner station set/seek and presets, and
the processor's auto-timer schedules. Check the last two against the reference
for query forms before building them.
