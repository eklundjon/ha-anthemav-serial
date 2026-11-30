#!/usr/bin/env python3
"""
Anthem AVM50 Serial Protocol Test
Tests every known command for queryability, zone support, and valid response format.
Also validates unsolicited push messages from the receiver.

Usage:
    python scripts/test_anthem.py [host] [--port PORT] [--monitor SECONDS] [--monitor-only]

host and port default to $ANTHEM_HOST and $ANTHEM_PORT.
"""

import argparse
import asyncio
import os
import re
from dataclasses import dataclass
from datetime import datetime

# ── Constants ─────────────────────────────────────────────────────────────────

DEFAULT_PORT = 4999  # the integration's default serial-gateway port
QUERY_TIMEOUT    = 2.0   # seconds to wait for a response
INTER_QUERY_WAIT = 0.15  # seconds between queries
DEFAULT_MONITOR  = 30    # seconds to listen for unsolicited messages

# ── Enum maps ─────────────────────────────────────────────────────────────────

SOURCES = {
    "0": "CD", "1": "2-Ch BAL", "2": "6-Ch SE", "3": "Tape", "4": "Tuner",
    "5": "DVD1", "6": "TV1", "7": "SAT1", "8": "VCR", "9": "AUX",
    "c": "current", "d": "DVD2", "e": "DVD3", "f": "DVD4",
    "g": "TV2", "h": "TV3", "i": "TV4", "j": "SAT2",
}
DECODER_STATUS = {
    "0": "Stereo", "1": "Dolby Digital", "2": "DTS", "3": "MPEG",
    "4": "6-Ch", "5": "2-Ch Analog Direct", "6": "No Signal",
    "7": "Dolby Digital Plus", "8": "Dolby TrueHD", "9": "DTS-HD",
}
DECODER_FLAGS = {
    "0": "No Signal", "1": "Mono", "2": "2Ch Unflagged", "3": "2Ch Flagged",
    "4": "6Ch Unflagged Dolby", "5": "Dolby Digital 5.1 EX",
    "6": "6Ch Unflagged DTS", "7": "DTS EX Matrix", "8": "DTS EX Discrete",
    "9": "6Ch Analog/PCM", "A": "8 Channel",
}
SOURCE_TYPE = {
    "0": "Digital", "1": "DTS 24/96", "2": "Analog DSP", "3": "Analog Direct",
    "4": "Auto Digital", "5": "DTS-HD Low Bit Rate", "6": "DTS-HD Master Audio",
    "7": "DTS-ES Discrete", "8": "DTS-HD Matrix", "9": "PCM",
    "a": "Dolby Digital", "b": "DTS Digital Surround", "c": "Dolby Digital Plus",
    "d": "Dolby TrueHD", "e": "DTS-HD High Resolution",
}
FX_MODES = {
    "0": "Off", "1": "AnthemLogic Music", "2": "AnthemLogic Cinema",
    "3": "ProLogic IIx Music", "4": "ProLogic IIx Movie", "5": "ProLogic",
    "6": "Neo:6 Music", "7": "Neo:6 Cinema", "8": "All-Channel Stereo",
    "9": "All-Channel Mono", "A": "Mono", "B": "Mono Academy",
    "C": "ProLogic IIx Matrix", "D": "ProLogic IIx Game",
}
DOLBY_EX_FX = {
    "0": "Off", "1": "Dolby Digital EX", "2": "THX Surround EX",
    "3": "ProLogic IIx Movie", "4": "ProLogic IIx Movie THX",
    "5": "ProLogic IIx Music", "6": "Neo:6", "7": "Neo:6 THX",
}
DOLBY_DIGITAL_FX = {
    "0": "Off", "1": "THX Cinema 5.1", "2": "THX Ultra2 Cinema",
    "3": "THX Music", "4": "THX Surround EX", "5": "THX Games",
    "6": "PLIIx Movie", "7": "PLIIx Movie THX", "8": "PLIIx Music",
    "9": "Dolby Digital EX", "A": "Neo:6", "B": "Neo:6 THX",
}
DTS_FX = {
    "0": "Off", "1": "THX Cinema 5.1", "2": "THX Ultra2 Cinema",
    "3": "THX Music", "4": "Neo:6 THX", "5": "THX Games",
    "6": "PLIIx Movie", "7": "PLIIx Movie THX", "8": "PLIIx Music",
    "9": "Dolby Digital EX", "A": "Neo:6",
}
DTS_MATRIX_FX = {
    "0": "Off", "1": "Off", "2": "THX Cinema",
    "3": "Off", "4": "THX Cinema", "5": "Off", "6": "Off",
}
ON_OFF = {"0": "Off", "1": "On"}
COMPRESSION = {"0": "Normal", "1": "Reduced", "2": "Night"}
SLEEP_TIMER = {"0": "Off", "1": "30 min", "2": "60 min", "3": "90 min"}
AC3_STATUS = {"0": "Not AC3", "1": "2-Channel", "2": "Multichannel"}
THX_CINEMA_GAMES = {"0": "Off", "1": "THX Cinema", "2": "THX Games"}
THX_CINEMA_GAME  = {"0": "Off", "1": "THX Cinema", "2": "THX Game"}
THX_CINEMA       = {"0": "Off", "1": "THX Cinema"}

# ── Command definitions ───────────────────────────────────────────────────────

@dataclass
class Cmd:
    name: str
    suffix: str           # appended to prefix+zone (or just prefix for globals)
    zones: list[int]      # use [0] for global/non-zone commands
    prefix: str = ""      # explicit prefix overrides "P{zone}"; e.g. "H", "TT", "S"
    src_prefix: bool = False   # response prepends active source index
    enum: dict | None = None   # single-char enum response
    frange: tuple | None = None  # (min, max) for float response
    text: bool = False          # free-text response (e.g. processing mode)
    note: str = ""              # human note shown in report

def cmd_prefix(cmd: "Cmd", zone: int) -> str:
    """Return the full command prefix (before '?') for a given zone."""
    return cmd.prefix if cmd.prefix or zone == 0 else f"P{zone}"

CMDS: list[Cmd] = [
    # ── Basic controls ───────────────────────────────────────────────────────
    Cmd("power",              "P",    [1,2,3], enum=ON_OFF),
    Cmd("source",             "S",    [1,2,3], enum=SOURCES),
    Cmd("volume",             "VM",   [1],     frange=(-95.5, 31.5)),
    Cmd("volume_z23",         "V",    [2,3],   frange=(-95.5, 31.5)),
    Cmd("mute",               "M",    [1,2,3], enum=ON_OFF, note="not queryable — use combined status P{z}?"),
    Cmd("combined_status",    "",     [1,2,3], note="P{z}? — response varies by zone"),
    # ── Decoder / format ─────────────────────────────────────────────────────
    Cmd("decoder",            "D",    [1],     src_prefix=True, enum=DECODER_STATUS),
    Cmd("decoder_flags",      "DF",   [1],     src_prefix=True, enum=DECODER_FLAGS),
    Cmd("source_type",        "DS",   [1],     src_prefix=True, enum=SOURCE_TYPE),
    Cmd("processing_mode",    "Q",    [1,2,3], text=True),
    Cmd("ac3_status",         "A",    [1],     src_prefix=True, enum=AC3_STATUS),
    Cmd("ac3_dialog_norm",    "AD",   [1],     src_prefix=True, frange=(-31, 0)),
    # ── DSP ──────────────────────────────────────────────────────────────────
    Cmd("compression",        "C",    [1],     enum=COMPRESSION),
    Cmd("tone_bypass",        "TE",   [1,2,3], enum=ON_OFF),
    Cmd("sleep_timer",        "Z",    [1,2,3], enum=SLEEP_TIMER, note="not queryable"),
    # ── FX modes ─────────────────────────────────────────────────────────────
    Cmd("audio_fx",           "E",    [1],     src_prefix=True, enum=FX_MODES),
    Cmd("dolby_stereo_fx",    "EF",   [1],     src_prefix=True, enum=FX_MODES),
    Cmd("dolby_ex_fx",        "EE",   [1],     src_prefix=True, enum=DOLBY_EX_FX),
    Cmd("dts_matrix_fx",      "ES",   [1],     src_prefix=True, enum=DTS_MATRIX_FX),
    Cmd("dolby_stereo_thx",   "EU",   [1],     src_prefix=True, enum=THX_CINEMA_GAMES),
    Cmd("stereo_thx",         "ET",   [1],     src_prefix=True, enum=THX_CINEMA_GAME),
    Cmd("seven_ch_thx",       "EW",   [1],     src_prefix=True, enum=THX_CINEMA),
    Cmd("dolby_digital_fx",   "EX",   [1],     src_prefix=True, enum=DOLBY_DIGITAL_FX),
    Cmd("six_ch_fx",          "EY",   [1],     src_prefix=True, enum=DOLBY_DIGITAL_FX),
    Cmd("dts_fx",             "ED",   [1],     src_prefix=True, enum=DTS_FX),
    Cmd("prologic_panorama",  "EMP",  [1],     src_prefix=True, enum=ON_OFF),
    Cmd("prologic_width",     "EMC",  [1],     src_prefix=True, frange=(0, 7)),
    Cmd("prologic_dimension", "EMD",  [1],     src_prefix=True, frange=(0, 6)),
    Cmd("neo6_center_gain",   "EMG",  [1],     src_prefix=True, frange=(0, 5)),
    Cmd("thx_reeq_thx",       "ER",   [1],     src_prefix=True, enum=ON_OFF),
    Cmd("thx_reeq_nonthx",    "EN",   [1],     src_prefix=True, enum=ON_OFF),
    # ── Volume trims ─────────────────────────────────────────────────────────
    Cmd("trim_front",         "VF",   [1],     frange=(-10, 10)),
    Cmd("trim_center",        "VC",   [1],     frange=(-10, 10)),
    Cmd("trim_surround",      "VR",   [1],     frange=(-10, 10)),
    Cmd("trim_back",          "VB",   [1],     frange=(-10, 10)),
    Cmd("trim_sub",           "VS",   [1],     frange=(-30, 20)),
    Cmd("trim_lfe",           "VL",   [1],     frange=(-10, 0)),
    # ── Balance ──────────────────────────────────────────────────────────────
    Cmd("balance",            "LM",   [1],     frange=(-10, 10)),
    Cmd("balance_front",      "LF",   [1],     frange=(-10, 10)),
    Cmd("balance_surround",   "LR",   [1],     frange=(-10, 10)),
    Cmd("balance_back",       "LB",   [1],     frange=(-10, 10)),
    Cmd("balance_z23",        "L",    [2,3],   frange=(-10, 10)),
    # ── Bass ─────────────────────────────────────────────────────────────────
    Cmd("bass",               "BM",   [1],     frange=(-12, 12)),
    Cmd("bass_front",         "BF",   [1],     frange=(-12, 12)),
    Cmd("bass_center",        "BC",   [1],     frange=(-12, 12)),
    Cmd("bass_surround",      "BR",   [1],     frange=(-12, 12)),
    Cmd("bass_rear",          "BB",   [1],     frange=(-12, 12)),
    Cmd("bass_z23",           "B",    [2,3],   frange=(-12, 12)),
    # ── Treble ───────────────────────────────────────────────────────────────
    Cmd("treble",             "TM",   [1],     frange=(-12, 12)),
    Cmd("treble_front",       "TF",   [1],     frange=(-12, 12)),
    Cmd("treble_center",      "TC",   [1],     frange=(-12, 12)),
    Cmd("treble_surround",    "TR",   [1],     frange=(-12, 12)),
    Cmd("treble_rear",        "TB",   [1],     frange=(-12, 12)),
    Cmd("treble_z23",         "T",    [2,3],   frange=(-12, 12)),
    # ── Global ───────────────────────────────────────────────────────────────
    Cmd("unit_info",          "",     [0], prefix="",   text=True,  note="returns AVM version string"),
    # ── Headphone ────────────────────────────────────────────────────────────
    Cmd("hp_status",          "",     [0], prefix="H",  text=True,  note="HSuVvMw — source/vol/mute"),
    Cmd("hp_volume",          "V",    [0], prefix="H",  frange=(-70, 10)),
    # ── Tuner ────────────────────────────────────────────────────────────────
    Cmd("tuner_freq",         "T",    [0], prefix="T",  text=True,  note="push-only — device sends TAT/TFT when tuner source selected"),
    # ── Display / front panel ────────────────────────────────────────────────
    Cmd("onscreen_enable",    "OS",   [0], prefix="S",  enum=ON_OFF,        note="may not be queryable"),
    Cmd("onscreen_video",     "OV",   [0], prefix="S",  enum={"0": "Composite", "1": "S-Video"}, note="may not be queryable"),
    Cmd("onscreen_timeout",   "OT",   [0], prefix="S",  text=True,          note="1-30 or A (always)"),
    Cmd("onscreen_position",  "OP",   [0], prefix="S",  enum={"0": "Top", "1": "Mid", "2": "Bottom"}, note="may not be queryable"),
    Cmd("fp_hi_intensity",    "FPH",  [0], prefix="S",  frange=(0, 15),     note="may not be queryable"),
    Cmd("fp_med_intensity",   "FPM",  [0], prefix="S",  frange=(0, 15),     note="may not be queryable"),
    Cmd("fp_lo_intensity",    "FPL",  [0], prefix="S",  frange=(0, 15),     note="may not be queryable"),
    Cmd("fp_wakeup",          "FPW",  [0], prefix="S",  enum={"0": "No", "1": "Up 1", "2": "Hi"}, note="may not be queryable"),
    Cmd("front_panel",        "P",    [0], prefix="F",  enum={"0": "Off", "1": "Low", "2": "Med", "3": "Hi"}, note="may not be queryable"),
]

# ── Response validation ───────────────────────────────────────────────────────

def validate_response(cmd: Cmd, zone: int, response: str) -> tuple[str, str]:
    """Returns (status, detail). status: PASS | FAIL | NO RESPONSE | NOT SUPPORTED"""
    if response is None:
        return "NO RESPONSE", "timeout"
    if response in ("Invalid Command", "Parameter Out-of-range"):
        return "NOT SUPPORTED", response

    # Combined / free-form status (empty suffix or text): just show it as-is
    if cmd.suffix == "" or (cmd.text and not cmd.enum and not cmd.frange):
        return "PASS", response

    pfx = cmd_prefix(cmd, zone) + cmd.suffix
    if not response.startswith(pfx):
        return "UNEXPECTED", f"got {response!r}"

    raw = response[len(pfx):]
    if cmd.src_prefix and raw:
        raw = raw[1:]   # strip leading source-index character
    raw = raw.strip()

    if cmd.text:
        return "PASS", f"{raw!r}"

    if cmd.enum is not None:
        label = cmd.enum.get(raw)
        if label:
            return "PASS", f"{raw} → {label}"
        return "FAIL", f"unknown value {raw!r} (valid: {sorted(cmd.enum)})"

    if cmd.frange is not None:
        try:
            val = float(raw)
            lo, hi = cmd.frange
            in_range = lo <= val <= hi
            detail = f"{val:+.1f} (range {lo:+g} to {hi:+g})"
            return ("PASS" if in_range else "OUT OF RANGE"), detail
        except ValueError:
            return "FAIL", f"expected float, got {raw!r}"

    return "PASS", raw

# ── Push message validator ────────────────────────────────────────────────────

_PUSH_PATTERNS: list[tuple[re.Pattern, str]] = []

def _build_push_patterns():
    # Exact / typed patterns first (most specific)
    for z in (1, 2, 3):
        _PUSH_PATTERNS.extend([
            (re.compile(rf"^P{z}P[01]$"),                         f"zone {z} power"),
            (re.compile(rf"^P{z}VM?[+-]?\d+\.\d+$"),             f"zone {z} volume"),
            (re.compile(rf"^P{z}M[01]$"),                         f"zone {z} mute"),
            (re.compile(rf"^P{z}S[0-9c-j]$"),                     f"zone {z} source"),
            (re.compile(rf"^P{z}S[0-9c-j]V[+-]?\d+\.\d+M[01]"),  f"zone {z} combined status"),
            (re.compile(rf"^P{z}B[+-]?\d+\.\d+$"),               f"zone {z} bass_z23"),
            (re.compile(rf"^P{z}T[+-]?\d+\.\d+$"),               f"zone {z} treble_z23"),
            (re.compile(rf"^P{z}L[+-]?\d+\.\d+$"),               f"zone {z} balance_z23"),
        ])

    # Per-command prefix patterns — sorted longest suffix first to avoid
    # short suffixes (e.g. "T") swallowing longer ones (e.g. "TE", "TM").
    # Use .* so bare responses like P1Q are also classified.
    per_zone: list[tuple[int, int, str, str]] = []  # (suffix_len, zone, suffix, name)
    for z in (1, 2, 3):
        for cmd in CMDS:
            if cmd.suffix and z in cmd.zones:
                per_zone.append((len(cmd.suffix), z, cmd.suffix, cmd.name))
    # Sort by suffix length descending so longer suffixes (e.g. "TE") match before shorter (e.g. "T")
    per_zone_sorted = sorted(per_zone, key=lambda x: -x[0])
    for _, z, suffix, name in per_zone_sorted:
        _PUSH_PATTERNS.append((
            re.compile(rf"^P{z}{re.escape(suffix)}.*$"),
            f"zone {z} {name}",
        ))

    _PUSH_PATTERNS.extend([
        # Headphone
        (re.compile(r"^HS[0-9c-j]V[+-]?\d+\.\d+M[01]"),  "headphone status"),
        (re.compile(r"^HV[+-]?\d+\.\d+$"),                "headphone volume"),
        (re.compile(r"^HM[01]$"),                          "headphone mute"),
        # Tuner (device sends a space before the value: "TAT 530", "TFT 87.5")
        (re.compile(r"^TAT\s*\d+$"),                       "tuner AM frequency"),
        (re.compile(r"^TFT\s*[\d.]+$"),                    "tuner FM frequency"),
        # Zone 4 (Rec/monitor output — source-only, no volume control)
        (re.compile(r"^P4S[0-9c-j]$"),                     "zone 4 source"),
        # Global
        (re.compile(r"^AVM\b"),                            "firmware version string"),
        (re.compile(r"^E\d+$"),                            "error code"),
        (re.compile(r"^Main\b"),                           "main zone status text"),
        (re.compile(r"^Zone2 Off$"),                       "zone 2 off message"),
        (re.compile(r"^Unit Off$"),                        "unit off message"),
        (re.compile(r"^Already in use$"),                  "digital input conflict"),
        (re.compile(r"^Parameter Out-of-range$"),           "parameter out of range"),
        (re.compile(r"^Invalid Command$"),                  "invalid command"),
    ])

_build_push_patterns()

def classify_push(msg: str) -> tuple[str, str]:
    for pat, desc in _PUSH_PATTERNS:
        if pat.match(msg):
            return "KNOWN", desc
    return "UNKNOWN", ""

# ── Connection ────────────────────────────────────────────────────────────────

class Connection:
    def __init__(self, host: str, port: int):
        self.host = host
        self.port = port
        self._reader = None
        self._writer = None
        self._queue: asyncio.Queue = asyncio.Queue()
        self.unsolicited: list[tuple[str, str, str]] = []  # (ts, msg, classification)
        self._lock = asyncio.Lock()

    async def connect(self):
        self._reader, self._writer = await asyncio.open_connection(self.host, self.port)
        asyncio.create_task(self._listen())

    async def _listen(self):
        buf = b""
        while True:
            try:
                chunk = await self._reader.read(4096)
                if not chunk:
                    break
                buf += chunk
                # Split on \n or \r — handle \r\n, \n, and \r line endings
                while True:
                    for sep in (b"\r\n", b"\n", b"\r"):
                        idx = buf.find(sep)
                        if idx != -1:
                            msg = buf[:idx].decode(errors="replace").strip()
                            buf = buf[idx + len(sep):]
                            if msg:
                                await self._queue.put(msg)
                            break
                    else:
                        break  # no separator found — wait for more data
            except Exception:
                break

    async def query(self, command: str, expected_prefix: str) -> str | None:
        """Send a query and return the first response matching expected_prefix.
        Messages that don't match are classified as unsolicited."""
        async with self._lock:
            self._writer.write((command + "\n").encode())
            await self._writer.drain()
            deadline = asyncio.get_event_loop().time() + QUERY_TIMEOUT
            while True:
                remaining = deadline - asyncio.get_event_loop().time()
                if remaining <= 0:
                    return None
                try:
                    msg = await asyncio.wait_for(self._queue.get(), timeout=remaining)
                    if not expected_prefix or msg.startswith(expected_prefix):
                        return msg
                    # Not the response we wanted — classify as unsolicited
                    ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
                    status, desc = classify_push(msg)
                    self.unsolicited.append((ts, msg, f"{status}: {desc}" if desc else status))
                except TimeoutError:
                    return None

    async def drain_unsolicited(self, duration: float):
        """Collect unsolicited messages for `duration` seconds, printing each in real time."""
        deadline = asyncio.get_event_loop().time() + duration
        next_heartbeat = asyncio.get_event_loop().time() + 10
        while True:
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                break
            wait = min(remaining, max(0, next_heartbeat - asyncio.get_event_loop().time()))
            try:
                msg = await asyncio.wait_for(self._queue.get(), timeout=wait)
                ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
                status, desc = classify_push(msg)
                cls = f"{status}: {desc}" if desc else status
                self.unsolicited.append((ts, msg, cls))
                print(f"  {ts}  {msg:<40} {cls}", flush=True)
            except TimeoutError:
                now = asyncio.get_event_loop().time()
                if now >= next_heartbeat:
                    secs_left = int(deadline - now)
                    print(f"  (listening... {secs_left}s remaining)", flush=True)
                    next_heartbeat = now + 10

    async def close(self):
        if self._writer:
            self._writer.close()

# ── Test runner ───────────────────────────────────────────────────────────────

@dataclass
class Result:
    zone: int
    cmd: Cmd
    query: str
    response: str | None
    status: str
    detail: str

async def run_tests(conn: Connection) -> list[Result]:
    results = []
    total = sum(len(c.zones) for c in CMDS)
    done = 0
    for cmd in CMDS:
        for zone in cmd.zones:
            done += 1
            pfx = cmd_prefix(cmd, zone)
            query = f"{pfx}{cmd.suffix}?"
            # Empty suffix: accept any response starting with the prefix
            expected_prefix = pfx if cmd.suffix == "" else f"{pfx}{cmd.suffix}"

            print(f"  [{done:3d}/{total}] {query:<16}", end="", flush=True)
            response = await conn.query(query, expected_prefix)
            status, detail = validate_response(cmd, zone, response)
            results.append(Result(zone, cmd, query, response, status, detail))

            note = f"  ({cmd.note})" if cmd.note else ""
            resp_str = repr(response) if response else "—"
            print(f" → {resp_str:<35} [{status}] {detail}{note}")

            await asyncio.sleep(INTER_QUERY_WAIT)
    return results

# ── Report ────────────────────────────────────────────────────────────────────

STATUS_ORDER = ["PASS", "OUT OF RANGE", "FAIL", "UNEXPECTED", "NOT SUPPORTED", "NO RESPONSE"]

def print_report(results: list[Result], unsolicited: list[tuple[str, str, str]]):
    W = 80
    print("\n" + "═" * W)
    print("ANTHEM AVM50 PROTOCOL TEST — SUMMARY")
    print("═" * W)

    if results:
        from collections import Counter
        counts = Counter(r.status for r in results)
        print(f"\n  Queries sent : {len(results)}")
        for s in STATUS_ORDER:
            if counts[s]:
                print(f"  {s:<18}: {counts[s]}")

        # Failures / unexpected
        problems = [r for r in results if r.status not in ("PASS", "NOT SUPPORTED", "NO RESPONSE")]
        if problems:
            print(f"\n── Issues {'─' * (W - 10)}")
            for r in problems:
                print(f"  {r.query:<14} zone {r.zone}  [{r.status}]  {r.detail}")

        # Not supported summary
        unsup = [r for r in results if r.status == "NOT SUPPORTED"]
        if unsup:
            print(f"\n── Not Supported ({len(unsup)}) {'─' * (W - 22)}")
            for r in unsup:
                print(f"  {r.query:<14}  {r.response}")

    # Unsolicited messages
    if unsolicited:
        known   = [u for u in unsolicited if u[2].startswith("KNOWN")]
        unknown = [u for u in unsolicited if u[2].startswith("UNKNOWN")]

        print(f"\n── Unsolicited Messages ({len(unsolicited)}) {'─' * (W - 26)}")
        for ts, msg, cls in known:
            print(f"  {ts}  {msg:<40} {cls}")
        if unknown:
            print(f"\n  ── Unrecognized ({len(unknown)}) ──")
            for ts, msg, _ in unknown:
                print(f"  {ts}  {msg!r}")
    else:
        print("\n  No unsolicited messages captured.")

    print("\n" + "═" * W)

# ── Main ──────────────────────────────────────────────────────────────────────

async def main():
    ap = argparse.ArgumentParser(description="Anthem AVM50 protocol test")
    ap.add_argument("host", nargs="?", default=os.environ.get("ANTHEM_HOST"),
                    help="serial gateway host or IP (default: $ANTHEM_HOST)")
    ap.add_argument("--port", type=int, default=int(os.environ.get("ANTHEM_PORT", DEFAULT_PORT)),
                    help=f"serial gateway port (default: $ANTHEM_PORT, else {DEFAULT_PORT})")
    ap.add_argument("--monitor", type=float, default=DEFAULT_MONITOR, metavar="SECS",
                    help=f"Seconds to listen for unsolicited messages after queries (default {DEFAULT_MONITOR})")
    ap.add_argument("--monitor-only", action="store_true",
                    help="Skip queries; only listen for unsolicited messages")
    args = ap.parse_args()
    if not args.host:
        ap.error("give a host, or set ANTHEM_HOST")

    print(f"Connecting to {args.host}:{args.port}...")
    conn = Connection(args.host, args.port)
    await conn.connect()
    print("Connected.\n")

    results = []
    if not args.monitor_only:
        total = sum(len(c.zones) for c in CMDS)
        print(f"Sending {total} queries ({len(CMDS)} commands × zones)...\n")
        results = await run_tests(conn)
        print_report(results, [])

    if args.monitor > 0:
        print(f"\nListening for {args.monitor:.0f}s — adjust controls on the device now...\n")
        await conn.drain_unsolicited(args.monitor)
        print("\n(monitor complete)")
        print_report([], conn.unsolicited)
    elif results:
        # No monitor — append unsolicited to the already-printed report isn't needed,
        # but reprint full combined report if there were any unsolicited during queries.
        if conn.unsolicited:
            print_report(results, conn.unsolicited)

    await conn.close()

if __name__ == "__main__":
    asyncio.run(main())
