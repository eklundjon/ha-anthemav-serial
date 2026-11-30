#!/usr/bin/env python3
"""Read-only probe of the Anthem's video-processing status commands.

Investigates which video "mode" fields the device actually reports, to scope a
VFD-style custom card (see the sound-mode/video-status planning notes).

SAFETY: this script sends ONLY queries — status (`?`) and the documented
read-only video queries (`f...?`, `SG...?`, `SCF...?`). It never sends a `set`
command and never touches `SN` (which renames inputs). See the protocol notes:
`SN` is write-only and probing it with `?` is destructive.

Usage:
    python scripts/probe_video.py [host] [--port PORT] [--source N]

host and port default to $ANTHEM_HOST and $ANTHEM_PORT.

If --source is omitted, the active main-zone source is detected from `P1?`.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import time

DEFAULT_PORT = 4999  # the integration's default serial-gateway port

# Read-only video queries, keyed by active source char `n` (filled at runtime).
# (label, command-template). {n} = source char, {m} = output-config number.
PER_SOURCE_QUERIES = [
    ("scale/aspect mode",     "fa?{n}"),
    ("crop input window",     "fW?{n}"),
    ("input color space",     "fS?{n}"),
    ("film mode",             "fF?{n}"),
    ("RGB mode",              "fR?{n}"),
    ("scale gamma mode",      "fG?{n}"),
    ("output frame lock",     "fi?{n}"),
    ("active video-out cfg",  "SCF{n}?"),
]

# Output-format queries, keyed by output-config number `m` (1..2 probed).
PER_CONFIG_QUERIES = [
    ("output res (digital)",  "SGR{m}?"),
    ("output res (analog)",   "SGA{m}?"),
    ("output color space",    "SGS{m}?"),
    ("output data format",    "SGD{m}?"),
    ("preferred output",      "SGP{m}?"),
]

# Context reads (also confirm the audio-side effect query for the sound-mode work).
CONTEXT_QUERIES = [
    ("identity",          "?"),
    ("main status",       "P1?"),
    ("main source",       "P1S?"),
    ("audio effect (E)",  "P1E?"),
]


class Probe:
    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._lines: list[tuple[float, str]] = []
        self._reader_task: asyncio.Task | None = None

    async def connect(self) -> None:
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), timeout=8
        )
        self._reader_task = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        assert self._reader
        while True:
            line = await self._reader.readline()
            if not line:
                break
            msg = line.decode(errors="replace").strip()
            if msg:
                self._lines.append((time.time(), msg))

    async def query(self, label: str, cmd: str, wait: float = 0.5) -> list[str]:
        """Send one read-only command and return lines received in its window."""
        assert cmd.endswith("?") or "?" in cmd, f"refusing non-query command: {cmd!r}"
        assert not cmd.lower().startswith("sn"), "refusing SN (destructive)"
        start = len(self._lines)
        self._writer.write((cmd + "\n").encode())
        await self._writer.drain()
        await asyncio.sleep(wait)
        resp = [m for _, m in self._lines[start:]]
        print(f"  {label:<24} {cmd:<10} -> {resp if resp else '(no response)'}")
        return resp

    async def close(self) -> None:
        if self._reader_task:
            self._reader_task.cancel()
        if self._writer:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except Exception:
                pass


def _detect_source(status_lines: list[str]) -> str | None:
    """Pull the active source char from a P1? / P1S? response.

    Handles P1S{x}..., P1X{audio}{video}... (simulcast — returns video source z).
    """
    for m in status_lines:
        if sim := re.match(r"P1X([0-9c-j])([0-9c-j])", m):
            return sim.group(2)  # video source (what the f-queries key on)
        if std := re.match(r"P1S([0-9c-j])", m):
            return std.group(1)
    return None


async def main() -> None:
    ap = argparse.ArgumentParser(description="Read-only Anthem video-status probe")
    ap.add_argument("host", nargs="?", default=os.environ.get("ANTHEM_HOST"),
                    help="serial gateway host or IP (default: $ANTHEM_HOST)")
    ap.add_argument("--port", type=int, default=int(os.environ.get("ANTHEM_PORT", DEFAULT_PORT)),
                    help=f"serial gateway port (default: $ANTHEM_PORT, else {DEFAULT_PORT})")
    ap.add_argument("--source", help="Force source char (else auto-detected)")
    args = ap.parse_args()
    if not args.host:
        ap.error("give a host, or set ANTHEM_HOST")

    print(f"Connecting to {args.host}:{args.port} ...")
    probe = Probe(args.host, args.port)
    try:
        await probe.connect()
    except Exception as e:
        print(f"CONNECT FAILED: {type(e).__name__}: {e}")
        return
    print("Connected.\n")

    try:
        print("== context ==")
        status: list[str] = []
        for label, cmd in CONTEXT_QUERIES:
            status += await probe.query(label, cmd)

        source = args.source or _detect_source(status)
        if not source:
            print("\nCould not detect active source (zone off?). "
                  "Re-run with --source <char> once a video source is active.")
            return
        print(f"\n== per-source video queries (source = {source!r}) ==")
        for label, tmpl in PER_SOURCE_QUERIES:
            await probe.query(label, tmpl.format(n=source))

        print("\n== per-output-config queries (configs 1, 2) ==")
        for m in (1, 2):
            for label, tmpl in PER_CONFIG_QUERIES:
                await probe.query(f"{label} cfg{m}", tmpl.format(m=m))
    finally:
        await probe.close()
        print("\nDone.")


if __name__ == "__main__":
    asyncio.run(main())
