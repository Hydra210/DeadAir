"""Redis Streams transport for offloading Roblox browser joins to Render workers."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid

import redis.asyncio as redis

log = logging.getLogger(__name__)
STREAM = "deadair:browser-joins"
RESULT_PREFIX = "deadair:browser-join:result:"
RESULT_TTL = 240


async def run_remote_browser_join(group_id: int, timeout: float = 150.0):
    """Return (outcome, screenshot) or None when the queue is not configured/unavailable.

    Only the group ID is queued. Roblox cookies stay in each service's environment.
    Once a job is accepted, timeout/errors are raised rather than running it twice.
    """
    url = os.getenv("REDIS_URL")
    if not url:
        return None

    client = redis.from_url(url, decode_responses=True, socket_connect_timeout=3)
    job_id = uuid.uuid4().hex
    result_key = RESULT_PREFIX + job_id
    submitted = False
    try:
        await client.ping()
        await client.xadd(STREAM, {"job_id": job_id, "group_id": str(int(group_id))})
        submitted = True
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            value = await client.get(result_key)
            if value:
                payload = json.loads(value)
                if not payload.get("ok"):
                    raise RuntimeError(payload.get("error") or "Remote browser worker failed")
                return payload["outcome"], payload.get("screenshot")
            await asyncio.sleep(0.4)
        raise asyncio.TimeoutError("Remote browser worker did not finish before the deadline")
    except (redis.RedisError, OSError):
        if not submitted:
            log.warning("Browser worker queue unavailable; using local browser fallback", exc_info=True)
            return None
        raise
    finally:
        await client.aclose()


async def publish_result(client, job_id: str, outcome: str, screenshot: str | None = None,
                         error: str | None = None) -> None:
    payload = {"ok": error is None, "outcome": outcome, "screenshot": screenshot}
    if error:
        payload["error"] = error
    key = RESULT_PREFIX + job_id
    await client.set(key, json.dumps(payload), ex=RESULT_TTL)
