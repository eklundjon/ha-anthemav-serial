"""Tuner (Main off) then compression (Main on, muted) probe. Restores station,
compression and power. Presets are only read, never written.

Needs ANTHEM_HOST / ANTHEM_PORT (see .env) and a free gateway.
"""
import asyncio
import os
import re
import time

lines: list[tuple[float, str]] = []

async def main(host, port):
    r, w = await asyncio.wait_for(asyncio.open_connection(host, port), 10)
    t0 = time.monotonic()
    def log(s): print(f"{time.monotonic()-t0:7.2f} {s}", flush=True)
    async def reader():
        buf = b""
        while chunk := await r.read(256):
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                text = line.decode(errors="replace").strip()
                lines.append((time.monotonic(), text))
                if text:
                    log(f"< {text}")
    task = asyncio.create_task(reader())
    async def send(cmd, wait=0.6):
        log(f"> {cmd}")
        w.write((cmd + "\n").encode())
        await w.drain()
        await asyncio.sleep(wait)
    def last(prefix):
        for _, t in reversed(lines):
            if t.startswith(prefix):
                return t
        return None
    powered_on = False
    station = compression = None
    try:
        await send("P1P?", 1.5)
        if last("P1P") != "P1P0":
            log("!! no P1P0 reply (gateway busy, or Main not off): stopping")
            return
        # ── Tuner, Main off ──
        await send("TT?", 1.0)
        station = last("TFT") or last("TAT")
        log(f"== original station: {station!r}")
        for bank in (1, 2, 3):
            for p in range(1, 7):
                await send(f"TFS{bank}{p}?", 0.4)
        for p in range(1, 7):
            await send(f"TAS{p}?", 0.4)
        await send("TFT88.1", 1.5)      # direct set: echo?
        await send("TT?", 1.0)
        await send("TFTU", 1.5)         # step up
        await send("TFTD", 1.5)         # step down
        await send("T+", 5.0)           # seek: echo, progress?
        await send("TT?", 1.0)
        await send("TFP11", 1.5)        # recall FM1 preset 1
        await send("TT?", 1.0)
        # ── Compression, Main on muted ──
        await send("P1C?", 1.5)         # with Main off
        await send("P1P1;P1M1", 16.0)
        powered_on = True
        await send("P1C?", 2.0)
        compression = last("P1C")
        log(f"== original compression: {compression!r}")
        await send("P1C1", 2.0)
        await send("P1C?", 2.0)
        await send("P1C2", 2.0)
        await send("P1C?", 2.0)
    finally:
        if compression and re.fullmatch(r"P1C[012]", compression):
            await send(compression, 1.5)
            await send("P1C?", 1.5)
        if powered_on:
            await send("P1P0", 3.0)
        if station:
            m = re.fullmatch(r"(TFT|TAT)\s*([\d.]+)", station)
            if m:
                await send(f"{m.group(1)}{m.group(2)}", 1.5)
                await send("TT?", 1.5)
        await send("P1P?", 1.5)
        task.cancel()
        w.close()

asyncio.run(main(os.environ["ANTHEM_HOST"], int(os.environ["ANTHEM_PORT"])))
