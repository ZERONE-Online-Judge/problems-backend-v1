"""Dedicated dispatcher: SIGTERM drains current work without cancelling it."""
import asyncio
import json
import os
from pathlib import Path
import signal
import sys

from .background import background
from .config import settings

READY = Path("/tmp/problems-worker-ready.json")


async def run():
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    try:
        async with background():
            READY.write_text(json.dumps({"pid": os.getpid(), "release": settings.release_sha}))
            await stop.wait()
    finally:
        READY.unlink(missing_ok=True)


def health():
    data = json.loads(READY.read_text())
    assert data["release"] == settings.release_sha
    os.kill(data["pid"], 0)


if __name__ == "__main__":
    if sys.argv[1:] == ["health"]:
        health()
    elif not sys.argv[1:]:
        asyncio.run(run())
    else:
        raise SystemExit("Usage: python -m problems_service.worker [health]")
