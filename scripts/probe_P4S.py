#!/usr/bin/env python3
"""Capture what the record-output query (P4S?) returns, vs. main-zone power.

The Record output select sits at "unknown" when reloaded while the main zone is
off — the suspicion is that P4S? answers with zone-off text instead of P4Sx when
main is off (the same way P1TE? answers "Main Off"). This confirms it for real.

Read-only: it queries P1P? (main power) and P4S? and prints exactly what comes
back. Nothing is changed. Run it once with main OFF and once with main ON.

NOTE: the serial gateway is single-client — stop Home Assistant (or disable the
integration) first, or this will conflict with the integration's connection.

Usage:
    python scripts/probe_P4S.py [host] [--port PORT]

host and port default to $ANTHEM_HOST and $ANTHEM_PORT.
"""
from __future__ import annotations

import argparse
import asyncio
import os

DEFAULT_PORT = 4999  # the integration's default serial-gateway port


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
        """Send a query and return whatever lines arrive in the next moment."""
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
    ap = argparse.ArgumentParser(description="Capture P4S? reply vs. main power")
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
        print(f"\nP1P?  (main power) -> {await conn.query('P1P?')}")
        print(f"P4S?  (record source) -> {await conn.query('P4S?')}")
    finally:
        await conn.close()
        print("\nDone. (Nothing was changed.)")


if __name__ == "__main__":
    asyncio.run(main())
