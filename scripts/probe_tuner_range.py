"""Tuner probe: station echo and the accepted AM/FM ranges. Touches nothing but
the station, which it restores. Run with Main on a non-tuner input (silent).

Needs ANTHEM_HOST / ANTHEM_PORT (see .env) and a free gateway.
"""
import asyncio
import os
import re
import time

lines: list[str] = []

STEPS = [
    "TFT88.1", "TT?",
    "TAT530", "TT?",
    "TAT520", "TT?",
    "TAT1600", "TT?",
    "TAT1700", "TT?",
    "TAT1710", "TT?",
    "TAT1715", "TT?",
    "TFT87.4", "TT?",
    "TFT108.0", "TT?",
    "TFT88.15", "TT?",
]


async def main(host: str, port: int) -> None:
    r, w = await asyncio.wait_for(asyncio.open_connection(host, port), 10)
    t0 = time.monotonic()

    def log(s: str) -> None:
        print(f"{time.monotonic() - t0:7.2f} {s}", flush=True)

    async def reader() -> None:
        buf = b""
        while chunk := await r.read(256):
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                text = line.decode(errors="replace").strip()
                lines.append(text)
                if text and not re.match(r"^P1(C|TE)\d$", text):  # skip heartbeats
                    log(f"< {text}")

    task = asyncio.create_task(reader())

    async def send(cmd: str, wait: float = 1.0) -> None:
        log(f"> {cmd}")
        w.write((cmd + "\n").encode())
        await w.drain()
        await asyncio.sleep(wait)

    station = None
    try:
        await asyncio.sleep(1.0)  # let any buffered lines arrive first
        lines.clear()
        await send("P1P?")
        await send("TT?")
        station = next(
            (m.group(0) for t in reversed(lines) if (m := re.match(r"^T[AF]T\s*[\d.]+$", t))),
            None,
        )
        log(f"== original station: {station!r}")
        if station is None:
            return
        for cmd in STEPS:
            await send(cmd)
    finally:
        if station:
            band, value = re.match(r"^(T[AF]T)\s*([\d.]+)$", station).groups()
            await send(f"{band}{value}")
            await send("TT?")
        task.cancel()
        w.close()


asyncio.run(main(os.environ["ANTHEM_HOST"], int(os.environ["ANTHEM_PORT"])))
