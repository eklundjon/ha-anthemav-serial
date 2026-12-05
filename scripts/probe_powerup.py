#!/usr/bin/env python3
"""Power-up hold probe: how long a zone holds its replies after P{z}P1, and
whether the extra-attribute burst answers cleanly once the hold is over.

Starts from the zone off. Sends P{z}P1 and P{z}M1 (powered on muted), then one
P{z}P? at --probe-at seconds and waits for its answer, which marks the end of
the hold. Then sends the integration's extra-attribute batches (Main: the five
batches of ZONE_EXTRA_ATTRS) 0.5 s apart and reports any query that went
unanswered or drew an error. Listens to --listen seconds after power-on for the
unit's own end-of-power-up status messages. Leaves the zone on unless --off.

Needs ANTHEM_HOST / ANTHEM_PORT (see .env) and a free gateway.

Usage:
    python scripts/probe_powerup.py [--zone 1] [--probe-at 0.3] [--listen 25] [--off]
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import time
from pathlib import Path

_CONST_PATH = Path(__file__).resolve().parent.parent / "custom_components" / "anthemav_serial" / "const.py"
_ns: dict = {}
exec(compile("from __future__ import annotations\n" + _CONST_PATH.read_text(),
             str(_CONST_PATH), "exec"), _ns)

lines: list[tuple[float, str]] = []


async def main(host: str, port: int, zone: int, probe_at: float, listen: float, off: bool) -> None:
    r, w = await asyncio.wait_for(asyncio.open_connection(host, port), 10)
    t0 = time.monotonic()

    def now() -> float:
        return time.monotonic() - t0

    def log(s: str) -> None:
        print(f"{now():7.3f} {s}", flush=True)

    async def reader() -> None:
        buf = b""
        while chunk := await r.read(256):
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                text = line.decode(errors="replace").strip()
                if text:
                    lines.append((now(), text))
                    log(f"< {text}")

    task = asyncio.create_task(reader())

    async def send(cmd: str) -> float:
        log(f"> {cmd}")
        w.write((cmd + "\n").encode())
        await w.drain()
        return now()

    async def wait_for(pattern: str, since: float, timeout: float) -> float | None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            for t, text in lines:
                if t >= since and re.fullmatch(pattern, text):
                    return t
            await asyncio.sleep(0.02)
        return None

    zone_off = {1: "Main Off", 2: "Zone2 Off", 3: "Zone3 Off"}[zone]
    sent = await send(f"P{zone}P?")
    if await wait_for(rf"P{zone}P0|{zone_off}|Unit Off", sent, 3) is None:
        log(f"zone {zone} is not off; stopping")
        task.cancel()
        w.close()
        return

    t0 = time.monotonic()  # times from here on are relative to power-on
    lines.clear()
    await send(f"P{zone}P1")
    await send(f"P{zone}M1")
    await asyncio.sleep(max(0.0, probe_at - now()))
    sent = await send(f"P{zone}P?")
    answered = await wait_for(rf"P{zone}P1", sent, 30)
    if answered is None:
        log("no answer to the probe within 30 s")
    else:
        log(f"probe sent at {sent:.3f}, answered at {answered:.3f} (held {answered - sent:.3f} s)")

    suffixes = [s for _, s, _, _ in _ns["ZONE_EXTRA_ATTRS"]
                if zone == 1 or s not in _ns["ZONE_1_ONLY_QUERY_SUFFIXES"]]
    burst_start = now()
    for i in range(0, len(suffixes), 5):
        await send(";".join(f"P{zone}{s}?" for s in suffixes[i:i + 5]))
        await asyncio.sleep(0.5)
    await asyncio.sleep(max(3.0, listen - now()))

    replies = [text for t, text in lines if t >= burst_start]
    # Longest suffix first, as the integration parses them.
    by_len = sorted(suffixes, key=len, reverse=True)
    seen: set[str] = set()
    for text in replies:
        for s in by_len:
            if text.startswith(f"P{zone}{s}"):
                seen.add(s)
                break
    missing = [s for s in suffixes if s not in seen]
    errors = [text for text in replies if text in ("Invalid Command", "Parameter Out-of-range")]
    print(f"\nburst: {len(suffixes)} queries, missing {missing or 'none'}, errors {errors or 'none'}")

    if off:
        await send(f"P{zone}P0")
        await asyncio.sleep(1)
    task.cancel()
    w.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--zone", type=int, default=1, choices=(1, 2, 3))
    p.add_argument("--probe-at", type=float, default=0.3)
    p.add_argument("--listen", type=float, default=25.0)
    p.add_argument("--off", action="store_true", help="power the zone off afterwards")
    a = p.parse_args()
    host = os.environ.get("ANTHEM_HOST")
    if not host:
        raise SystemExit("set ANTHEM_HOST (see .env)")
    asyncio.run(main(host, int(os.environ.get("ANTHEM_PORT", "4999")), a.zone, a.probe_at, a.listen, a.off))
