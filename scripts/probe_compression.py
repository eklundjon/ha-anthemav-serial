"""Compression probe for a Main zone that is already on and playing.

Mutes Main for the test, then sets each P1C value, checking whether it's
accepted and echoed. Restores the original compression and mute state; never
changes power.

Needs ANTHEM_HOST / ANTHEM_PORT (see .env) and a free gateway.
"""
import asyncio
import os
import re
import time

lines: list[str] = []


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
                if text:
                    log(f"< {text}")

    task = asyncio.create_task(reader())

    async def send(cmd: str, wait: float = 1.5) -> None:
        log(f"> {cmd}")
        w.write((cmd + "\n").encode())
        await w.drain()
        await asyncio.sleep(wait)

    def last(pattern: str) -> re.Match[str] | None:
        for text in reversed(lines):
            if m := re.match(pattern, text):
                return m
        return None

    compression = None
    muted_by_us = False
    try:
        await send("P1P?")
        if last(r"^P1P([01])$") is None or last(r"^P1P([01])$").group(1) != "1":
            log("!! Main isn't on (or the gateway is busy): stopping")
            return
        await send("P1?")
        status = last(r"^P1S.V[+-]?[\d.]+M([01])")
        log(f"== combined status: {status.group(0) if status else None!r}")
        await send("P1D?")
        await send("P1C?")
        m = last(r"^P1C([012])$")
        compression = m.group(0) if m else None
        log(f"== original compression: {compression!r}")
        if status is None or status.group(1) == "0":
            await send("P1M1")
            muted_by_us = True
        for value in ("1", "2", "0"):
            await send(f"P1C{value}")
            await send("P1C?")
    finally:
        if compression:
            await send(compression)
            await send("P1C?")
        if muted_by_us:
            await send("P1M0")
        await send("P1?")
        task.cancel()
        w.close()


asyncio.run(main(os.environ["ANTHEM_HOST"], int(os.environ["ANTHEM_PORT"])))
