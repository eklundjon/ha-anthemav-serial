#!/usr/bin/env python3
"""Confirm whether sleep timer (P1Z?).

We marked the timer write-only on an unverified assumption. This
checks it for real: read P1Z?, and ONLY if that returns a value, set a different
brightness, verify the read-back changed, then restore the original. If P1Z?
returns nothing, nothing is changed.

NOTE: the serial gateway is single-client — stop Home Assistant (or disable the
integration) first, or this will conflict with the integration's connection.

Usage:
    python scripts/probe_P1Z.py [host] [--port PORT]

host and port default to $ANTHEM_HOST and $ANTHEM_PORT.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re

DEFAULT_PORT = 4999  # the integration's default serial-gateway port

_P1Z_RE = re.compile(r"^P1Z([0-3])$")
_LEVELS = {"0": "Off", "1": "30min", "2": "60min", "3": "90min"}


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

    async def query_p1z(self) -> str | None:
        """Send P1Z? and return the brightness key (0-3) from a P1Z response."""
        start = len(self._lines)
        self._writer.write(b"P1Z?\n")
        await self._writer.drain()
        await asyncio.sleep(0.6)
        for msg in self._lines[start:]:
            if m := _P1Z_RE.match(msg):
                return m.group(1)
        # Show whatever did come back, for diagnosis.
        extra = self._lines[start:]
        if extra:
            print(f"  (P1Z? returned non-matching: {extra})")
        return None

    async def set_p1z(self, key: str) -> None:
        print(f"  -> sending P1Z{key} ({_LEVELS.get(key, key)})")
        self._writer.write(f"P1Z{key}\n".encode())
        await self._writer.drain()
        await asyncio.sleep(0.5)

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
    ap = argparse.ArgumentParser(description="Confirm P1Z? (display brightness) query")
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
        orig = await conn.query_p1z()
        if orig is None:
            print("\nP1Z? did NOT return a brightness value — query not supported.")
            print("(Nothing was changed.)")
            return
        print(f"Current timer: P1Z{orig} ({_LEVELS[orig]})")

        target = "1" if orig != "1" else "2"
        try:
            print("\nSetting a different level to confirm the query tracks it...")
            await conn.set_p1z(target)
            after = await conn.query_p1z()
            ok = after == target
            print(f"  read back: P1Z{after} -> "
                  f"{'CONFIRMED — P1Z? is a live query' if ok else 'did not change as expected'}")
        finally:
            print("\nRestoring original brightness...")
            await conn.set_p1z(orig)
            restored = await conn.query_p1z()
            print(f"  read back: P1Z{restored} -> "
                  f"{'restored OK' if restored == orig else 'RESTORE MISMATCH (check the front panel)'}")
    finally:
        await conn.close()
        print("\nDone.")


if __name__ == "__main__":
    asyncio.run(main())
