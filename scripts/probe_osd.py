"""Show status, front-panel/OSD messages and setup-menu navigation on Main.

Powers Main on muted (P1P1;P1M1), unmutes only if the volume is at or below
-80 dB, runs the steps, then powers Main off. Menu navigation never sends
's' (select), so no setting can change.

Needs ANTHEM_HOST / ANTHEM_PORT (see .env) and a free gateway.
"""
import asyncio
import os
import re
import time

lines: list[str] = []

STEPS = [
    ("P1s", 5.0, "show status"),
    ("P1z1Hello from HA", 5.0, "message, line 1"),
    ("P1z2Line two test", 5.0, "message, line 2"),
    ("P1z1ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", 15.0, "long message, then wait"),
    ("P1Uo", 3.0, "menu: open"),
    ("P1Ud", 2.0, "menu: down"),
    ("P1Ud", 2.0, "menu: down"),
    ("P1Uu", 2.0, "menu: up"),
    ("P1Ue", 2.0, "menu: back"),
    ("P1Uq", 3.0, "menu: quit"),
    ("P2s", 1.5, "zone 2 status (zone 2 off)"),
    ("P3U", 1.5, "zone 3 menu (documented as absent)"),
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

    async def send(cmd: str, wait: float = 1.5, note: str = "") -> None:
        log(f"> {cmd}" + (f"   [{note}]" if note else ""))
        w.write((cmd + "\n").encode())
        await w.drain()
        await asyncio.sleep(wait)

    powered_on = False
    try:
        await asyncio.sleep(1.0)  # buffered lines from before we connected
        lines.clear()
        await send("P1P?")
        if "P1P0" not in lines:
            log("!! Main isn't off (or the gateway is busy): stopping")
            return
        await send("P1P1;P1M1", 16.0, "power on muted")
        powered_on = True
        await send("P1?", 2.0)
        m = next((m for t in reversed(lines) if (m := re.match(r"^P1S.V([+-]?[\d.]+)M", t))), None)
        volume = float(m.group(1)) if m else None
        log(f"== volume {volume}")
        if volume is not None and volume <= -80.0:
            await send("P1M0", 2.0, "unmute: near-silent volume")
        for cmd, wait, note in STEPS:
            await send(cmd, wait, note)
    finally:
        if powered_on:
            await send("P1P0", 2.0, "power off")
        task.cancel()
        w.close()


asyncio.run(main(os.environ["ANTHEM_HOST"], int(os.environ["ANTHEM_PORT"])))
