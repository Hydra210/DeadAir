"""Authenticated HTTP client for the separate DeadAir browser service."""
import asyncio
import base64
import logging
import os

import aiohttp

log = logging.getLogger(__name__)


async def run_remote_browser_join(group_id: int, timeout: float = 150.0, cookie: str = ""):
    url = os.getenv("BROWSER_WORKER_URL", "").rstrip("/")
    token = os.getenv("BROWSER_WORKER_TOKEN", "")
    if not url or not token:
        return None

    payload = {"group_id": int(group_id), "cookie": cookie}
    headers = {"Authorization": f"Bearer {token}"}
    request_timeout = aiohttp.ClientTimeout(total=timeout, connect=8, sock_read=timeout)
    try:
        async with aiohttp.ClientSession(timeout=request_timeout) as session:
            async with session.post(f"{url}/join", json=payload, headers=headers) as response:
                if response.status == 503:
                    log.warning("Remote browser worker is at capacity; using local browser")
                    return None
                if response.status != 200:
                    detail = (await response.text())[:300]
                    raise RuntimeError(f"Remote browser worker returned HTTP {response.status}: {detail}")
                result = await response.json()
                screenshot = result.get("screenshot")
                return result["outcome"], screenshot
    except (aiohttp.ClientError, asyncio.TimeoutError):
        log.exception("Remote browser worker unavailable")
        return None
