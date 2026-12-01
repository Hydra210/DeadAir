"""Authenticated HTTP client for the separate DeadAir browser service."""
import asyncio
import logging
import os
import time

import aiohttp

log = logging.getLogger(__name__)


async def run_remote_browser_join(group_id: int, timeout: float = 150.0):
    """Return (outcome, screenshot_b64), or None to use the local browser.

    A free Render Web Service sleeps when idle. Probe /health first so a cold
    start happens before the actual browser operation, with a bounded wait.
    """
    url = os.getenv("BROWSER_WORKER_URL", "").rstrip("/")
    token = os.getenv("BROWSER_WORKER_TOKEN", "")
    if not url or not token:
        return None

    headers = {"Authorization": f"Bearer {token}"}
    payload = {"group_id": int(group_id)}
    deadline = time.monotonic() + min(120.0, max(10.0, timeout - 25.0))

    # Wake a sleeping free instance. Retry transient startup/network failures;
    # don't immediately fall back locally just because Render is booting.
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        probe_timeout = aiohttp.ClientTimeout(
            total=min(20.0, remaining), connect=10.0, sock_read=min(20.0, remaining)
        )
        try:
            async with aiohttp.ClientSession(timeout=probe_timeout) as session:
                async with session.get(f"{url}/health") as response:
                    if response.status == 200:
                        break
                    log.warning("Browser worker health check returned HTTP %s", response.status)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            log.info("Waiting for the browser worker to wake")
        await asyncio.sleep(min(3.0, max(0.0, deadline - time.monotonic())))
    else:
        log.warning("Remote browser worker did not wake before the startup deadline")
        return None

    request_timeout = aiohttp.ClientTimeout(total=timeout, connect=10, sock_read=timeout)
    try:
        async with aiohttp.ClientSession(timeout=request_timeout) as session:
            async with session.post(f"{url}/join", json=payload, headers=headers) as response:
                if response.status == 503:
                    log.warning("Remote browser worker is at capacity; using local browser")
                    return None
                if response.status != 200:
                    detail = (await response.text())[:300]
                    raise RuntimeError(
                        f"Remote browser worker returned HTTP {response.status}: {detail}"
                    )
                result = await response.json()
                return result["outcome"], result.get("screenshot")
    except (aiohttp.ClientError, asyncio.TimeoutError):
        log.exception("Remote browser worker unavailable")
        return None
