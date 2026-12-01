"""Render background worker for Roblox browser-join jobs."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import signal
import uuid

import redis.asyncio as redis

from browser_join import click_join_button
from browser_job_queue import STREAM, publish_result

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("deadair.worker")
GROUP = "browser-workers"


async def ensure_group(client) -> None:
    try:
        await client.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
    except redis.ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


async def process_message(client, message_id: str, fields: dict) -> None:
    job_id = fields.get("job_id", "")
    try:
        group_id = int(fields["group_id"])
        cookie = os.getenv("ROBLOX_COOKIE", "")
        if not cookie:
            raise RuntimeError("ROBLOX_COOKIE is not configured on the worker")
        outcome, screenshot = await click_join_button(cookie, group_id)
        encoded = base64.b64encode(screenshot).decode("ascii") if screenshot else None
        await publish_result(client, job_id, outcome, encoded)
        log.info("Browser job completed: group=%s result=%s screenshot=%s",
                 group_id, outcome, bool(screenshot))
    except Exception as exc:
        log.exception("Browser job failed: job=%s", job_id)
        if job_id:
            await publish_result(client, job_id, "worker_error", error=str(exc)[:500])
    finally:
        await client.xack(STREAM, GROUP, message_id)


async def main() -> None:
    url = os.getenv("REDIS_URL")
    if not url:
        raise SystemExit("REDIS_URL is required for the DeadAir browser worker")
    client = redis.from_url(url, decode_responses=True, socket_connect_timeout=10)
    await client.ping()
    await ensure_group(client)
    consumer = f"{os.getenv('RENDER_INSTANCE_ID', 'worker')}-{uuid.uuid4().hex[:8]}"
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stopping.set)
        except NotImplementedError:
            pass

    log.info("DeadAir browser worker online: stream=%s consumer=%s", STREAM, consumer)
    try:
        while not stopping.is_set():
            # Recover jobs abandoned by a worker that crashed or was redeployed mid-task.
            claimed = await client.xautoclaim(
                STREAM, GROUP, consumer, min_idle_time=180000, start_id="0-0", count=1
            )
            messages = claimed[1] if len(claimed) > 1 else []
            if not messages:
                batches = await client.xreadgroup(
                    GROUP, consumer, {STREAM: ">"}, count=1, block=3000
                )
                messages = [message for _stream, batch in batches for message in batch]
            for message_id, fields in messages:
                await process_message(client, message_id, fields)
    finally:
        log.info("DeadAir browser worker shutting down")
        await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())
