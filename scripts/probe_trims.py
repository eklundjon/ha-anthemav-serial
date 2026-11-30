#!/usr/bin/env python3
"""Capture the per-zone tone-trim query replies (bass / treble / balance).

Confirms the exact reply format (the CSV documents Main as `P1BMsxx.x` but the
zone forms are undocumented) and the zone-off behavior, before trusting the
number entities' regexes. Read-only: queries power + each trim and prints what
comes back. Nothing is changed.

Run once with all zones ON, and once with a zone OFF, to see the zone-off reply.

NOTE: the serial gateway is single-client — stop Home Assistant (or disable the
integration) first.

Usage:
    python scripts/probe_trims.py [host] [--port PORT]

host and port default to $ANTHEM_HOST and $ANTHEM_PORT.
"""
from __future__ import annotations

import argparse
import asyncio
import os

DEFAULT_PORT = 4999  # the integration's default serial-gateway port

QUERIES = [
    "P1P?",                                  # Main power
    "P1BM?", "P1TM?", "P1LM?",               # Main master bass/treble/balance
    "P1VF?", "P1VC?", "P1VR?", "P1VB?", "P1VS?", "P1VL?",   # Main level (LEVEL buttons)
    "P1BF?", "P1BC?", "P1BR?", "P1BB?",      # Main per-channel bass
    "P1TF?", "P1TC?", "P1TR?", "P1TB?",      # Main per-channel treble
    "P1LF?", "P1LR?", "P1LB?",               # Main per-channel balance
    "P2P?", "P2B?", "P2T?", "P2L?",          # Zone 2
    "P3P?", "P3B?", "P3T?", "P3L?",          # Zone 3
]


class Conn:
    def __init__(self, host: str, port: int) -> None:
        self.host, self.port = host, port
        self._reader = self._writer = None
        self._lines: list[str] = []
        self._task = None

    async def connect(self) -> None:
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), timeout=8
        )
        self._task = asyncio.create_task(self._read())

    async def _read(self) -> None:
        while True:
            line = await self._reader.readline()
            if not line:
                break
            msg = line.decode(errors="replace").strip()
            if msg:
                self._lines.append(msg)

    async def query(self, command: str) -> list[str]:
        start = len(self._lines)
        self._writer.write(f"{command}\n".encode())
        await self._writer.drain()
        await asyncio.sleep(0.6)
        return self._lines[start:]

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
        if self._writer:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except Exception:
                pass


async def main() -> None:
    ap = argparse.ArgumentParser(description="Capture per-zone tone-trim replies")
    ap.add_argument("host", nargs="?", default=os.environ.get("ANTHEM_HOST"),
                    help="serial gateway host or IP (default: $ANTHEM_HOST)")
    ap.add_argument("--port", type=int, default=int(os.environ.get("ANTHEM_PORT", DEFAULT_PORT)),
                    help=f"serial gateway port (default: $ANTHEM_PORT, else {DEFAULT_PORT})")
    args = ap.parse_args()
    if not args.host:
        ap.error("give a host, or set ANTHEM_HOST")

    print(f"Connecting to {args.host}:{args.port} ...")
    conn = Conn(args.host, args.port)
    try:
        await conn.connect()
    except Exception as e:
        print(f"CONNECT FAILED: {type(e).__name__}: {e}")
        return

    try:
        for q in QUERIES:
            print(f"{q:6} -> {await conn.query(q)}")
    finally:
        await conn.close()
        print("\nDone. (Nothing was changed.)")


if __name__ == "__main__":
    asyncio.run(main())
