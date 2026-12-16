"""asyncio.run() that works from any thread.

A batch worker's thread holds Playwright's event loop, and asyncio.run() refuses to start inside a running loop:
"RuntimeError: asyncio.run() cannot be called from a running event loop"."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor


def run(coro):
    """asyncio.run(coro), in a fresh thread when this thread already runs an event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(1, thread_name_prefix="aioutil") as ex:
        return ex.submit(asyncio.run, coro).result()
