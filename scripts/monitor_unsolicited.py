#!/usr/bin/env python3
"""Passively listen for unsolicited Anthem messages and flag anything the
integration does NOT currently handle.

Sends NOTHING to the device — pure listen. Run it, then change inputs / adjust
controls on the unit; every push is classified against the integration's real
routing logic (mirrored from media_player.MessageRouter + AnthemZoneEntity):

  OK         parsed into an entity field
  IGNORED    recognized but intentionally dropped (headphone, zone4, error
             codes, "Unit Off", invalid-command acks)
  UNHANDLED  would hit a router "unrouted" / zone "unrecognized" warning
             <- these are the gaps worth looking at

The extra-attribute suffix list is loaded directly from const.py so it stays in
sync. Stdlib only; runs on the system python3.

Usage:
    python scripts/monitor_unsolicited.py [host] [--port PORT]

host and port default to $ANTHEM_HOST and $ANTHEM_PORT.
    (Ctrl-C to stop and print the summary.)
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import re
import time
from pathlib import Path

DEFAULT_PORT = 4999  # the integration's default serial-gateway port

# ── Load const.py standalone (no HA import) ──────────────────────────────────
# const.py has runtime-evaluated annotations using `X | None`, which fails on
# Python 3.9. Prepend a future-import so annotations are deferred, letting this
# run on the system python3 while still reading the live suffix list.
_CONST_PATH = Path(__file__).resolve().parent.parent / "custom_components" / "anthemav_serial" / "const.py"
_ns: dict = {}
exec(compile("from __future__ import annotations\n" + _CONST_PATH.read_text(),
             str(_CONST_PATH), "exec"), _ns)

# Per-zone extra-attr parsers, longest-suffix-first (mirrors media_player).
_EXTRA = sorted(_ns["ZONE_EXTRA_ATTRS"], key=lambda x: -len(x[1]))


def classify(msg: str) -> tuple[str, str]:
    """Return (level, detail). level in {OK, IGNORED, UNHANDLED}."""
    for z in (1, 2, 3):
        if msg.startswith(f"P{z}"):
            # Core fields (mirror AnthemZoneEntity.handle_message)
            if re.match(rf"P{z}P[01]$", msg):
                return "OK", f"zone{z} power"
            if re.match(rf"P{z}VM?[+-]?\d+\.\d+$", msg):
                return "OK", f"zone{z} volume"
            if re.match(rf"P{z}M[01]$", msg):
                return "OK", f"zone{z} mute"
            if re.match(rf"P{z}S[0-9c-j]$", msg) or re.match(rf"P{z}X[0-9c-j][0-9c-j]$", msg):
                return "OK", f"zone{z} source"
            if re.match(rf"P{z}S[0-9c-j]V[+-]?\d+\.\d+M[01]", msg) or \
               re.match(rf"P{z}X[0-9c-j][0-9c-j]V[+-]?\d+\.\d+M[01]", msg):
                return "OK", f"zone{z} combined status"
            for name, suffix, _enum, _src in _EXTRA:
                if re.match(rf"P{z}{re.escape(suffix)}(.*)$", msg):
                    return "OK", f"zone{z} {name}"
            return "UNHANDLED", f"zone{z} message, unknown suffix"

    if msg.startswith("H"):
        return "IGNORED", "headphone (parsed-but-dropped)"
    if re.match(r"TAT\s*\d+$", msg) or re.match(r"TFT\s*[\d.]+$", msg) or re.match(r"TH[012]$", msg):
        return "OK", "tuner"
    if msg.startswith("P4"):
        return "IGNORED", "zone 4 (rec)"
    if re.match(r"E\d+$", msg):
        return "IGNORED", "device error code"
    if msg in ("Main Off", "Zone2 Off", "Zone3 Off"):
        return "OK", "zone-off text"
    if msg == "Unit Off":
        return "IGNORED", "unit off"
    if msg in ("Invalid Command", "Parameter Out-of-range"):
        return "IGNORED", "command ack"
    if msg.startswith("AVM"):
        return "IGNORED", "firmware string"
    return "UNHANDLED", "unrouted"


async def main() -> None:
    ap = argparse.ArgumentParser(description="Passive Anthem push monitor")
    ap.add_argument("host", nargs="?", default=os.environ.get("ANTHEM_HOST"),
                    help="serial gateway host or IP (default: $ANTHEM_HOST)")
    ap.add_argument("--port", type=int, default=int(os.environ.get("ANTHEM_PORT", DEFAULT_PORT)),
                    help=f"serial gateway port (default: $ANTHEM_PORT, else {DEFAULT_PORT})")
    args = ap.parse_args()
    if not args.host:
        ap.error("give a host, or set ANTHEM_HOST")

    print(f"Connecting to {args.host}:{args.port} ...")
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(args.host, args.port), timeout=8
        )
    except Exception as e:
        print(f"CONNECT FAILED: {type(e).__name__}: {e}")
        return
    print("Connected. Listening (sending nothing) — change inputs now. Ctrl-C to stop.\n")

    unhandled: dict[str, int] = {}
    counts = {"OK": 0, "IGNORED": 0, "UNHANDLED": 0}
    try:
        while True:
            line = await reader.readline()
            if not line:
                print("\n(connection closed by device)")
                break
            msg = line.decode(errors="replace").strip()
            if not msg:
                continue
            level, detail = classify(msg)
            counts[level] += 1
            if level == "UNHANDLED":
                unhandled[msg] = unhandled.get(msg, 0) + 1
            ts = time.strftime("%H:%M:%S")
            mark = {"OK": "  ", "IGNORED": "··", "UNHANDLED": ">>"}[level]
            print(f"{ts} {mark} [{level:<9}] {msg:<28} {detail}")
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()

    print("\n" + "=" * 60)
    print(f"OK: {counts['OK']}   IGNORED: {counts['IGNORED']}   UNHANDLED: {counts['UNHANDLED']}")
    if unhandled:
        print("\nDistinct UNHANDLED messages (what we're not handling yet):")
        for m, n in sorted(unhandled.items(), key=lambda kv: -kv[1]):
            print(f"  {n:>4}x  {m!r}")
    else:
        print("\nNo unhandled messages seen.")


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
