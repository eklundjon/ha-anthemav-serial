#!/usr/bin/env python3
"""Confirm the main-zone listening mode is settable via P1E{source}{mode}.

The CSV documents `P1E,nx` = "set source n stereo input effects to x=0..d"
(off, AnthemLogic-Music, AnthemLogic-Cinema, PLIIx-Music, PLIIx-Movie, ...),
and `P1E?` echoes `P1E{source}{mode}`. This is a normal, reversible write — it
stores the per-source stereo/2.0 effect preference. It is NOT destructive like
`SN`.

This script:
  1. reads the current mode (P1E?),
  2. sets a DIFFERENT valid mode,
  3. verifies the change,
  4. ALWAYS restores the original mode (try/finally).

It changes only the stereo/2.0 listening-effect preference for the active
source, briefly, and puts it back. Usage:

    python scripts/probe_soundmode_set.py [host] [--port PORT]

host and port default to $ANTHEM_HOST and $ANTHEM_PORT.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re

DEFAULT_PORT = 4999  # the integration's default serial-gateway port

# Echoed query/status form: P1E<source><mode>, mode is a single char 0-9 / a-d.
_E_RE = re.compile(r"^P1E([0-9c-j])([0-9a-d])$")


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

    async def query_mode(self) -> tuple[str, str] | None:
        """Send P1E? and return (source, mode) from the echoed P1E response."""
        start = len(self._lines)
        self._writer.write(b"P1E?\n")
        await self._writer.drain()
        await asyncio.sleep(0.6)
        for msg in self._lines[start:]:
            if m := _E_RE.match(msg):
                return m.group(1), m.group(2)
        return None

    async def set_mode(self, source: str, mode: str) -> None:
        cmd = f"P1E{source}{mode}"
        print(f"  -> sending {cmd}")
        self._writer.write((cmd + "\n").encode())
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


_MODE_NAMES = {
    "0": "Off", "1": "AnthemLogic-Music", "2": "AnthemLogic-Cinema",
    "3": "PLIIx-Music", "4": "PLIIx-Movie", "5": "ProLogic", "6": "Neo:6-Music",
    "7": "Neo:6-Cinema", "8": "All-Ch Stereo", "9": "All-Ch Mono", "a": "Mono",
    "b": "Mono Academy", "c": "PLIIx-Matrix", "d": "PLIIx-Game",
}


def _name(mode: str) -> str:
    return _MODE_NAMES.get(mode, f"?({mode})")


async def main() -> None:
    ap = argparse.ArgumentParser(description="Confirm P1E listening-mode set (reversible)")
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
    print("Connected.\n")

    try:
        cur = await conn.query_mode()
        if not cur:
            print("Could not read current mode (P1E?). Is the main zone on? Aborting.")
            return
        source, orig = cur
        print(f"Current: source {source!r}, mode {orig!r} ({_name(orig)})")

        target = "0" if orig != "0" else "2"
        print(f"Test target: mode {target!r} ({_name(target)})\n")

        try:
            print("Setting test mode...")
            await conn.set_mode(source, target)
            after = await conn.query_mode()
            print(f"  read back: {after}")
            settable = after == (source, target)
            print(f"\n  RESULT: P1E set is {'CONFIRMED settable' if settable else 'NOT confirmed'}")
        finally:
            print("\nRestoring original mode...")
            await conn.set_mode(source, orig)
            restored = await conn.query_mode()
            print(f"  read back: {restored}  -> "
                  f"{'restored OK' if restored == (source, orig) else 'RESTORE MISMATCH (check device)'}")
    finally:
        await conn.close()
        print("\nDone.")


if __name__ == "__main__":
    asyncio.run(main())
