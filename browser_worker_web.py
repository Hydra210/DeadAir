"""Free-tier HTTP browser worker for DeadAir."""
from __future__ import annotations

import asyncio
import base64
import hmac
import logging
import os

from aiohttp import web

from browser_join import click_join_button, close_browser_runtime

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("deadair.browser_worker")
TOKEN = os.getenv("BROWSER_WORKER_TOKEN", "")
COOKIE = os.getenv("ROBLOX_COOKIE", "")
MAX_CONCURRENT = max(1, int(os.getenv("BROWSER_WORKER_CONCURRENCY", "1")))
_slots = asyncio.Semaphore(MAX_CONCURRENT)


@web.middleware
async def auth_middleware(request, handler):
    if request.path == "/health":
        return await handler(request)
    supplied = request.headers.get("Authorization", "")
    expected = f"Bearer {TOKEN}"
    if not TOKEN or not hmac.compare_digest(supplied, expected):
        raise web.HTTPUnauthorized()
    return await handler(request)


async def health(_request):
    return web.json_response({"ok": True, "service": "deadair-browser-worker"})


async def join(request):
    if not COOKIE:
        raise web.HTTPServiceUnavailable(text="Worker Roblox cookie is not configured")
    if _slots.locked():
        raise web.HTTPServiceUnavailable(text="Browser worker is busy")
    try:
        data = await request.json()
        group_id = int(data.get("group_id", 0))
    except (ValueError, TypeError):
        raise web.HTTPBadRequest(text="group_id must be an integer")
    if not 1 <= group_id <= 2**63 - 1:
        raise web.HTTPBadRequest(text="Invalid group_id")

    async with _slots:
        try:
            outcome, screenshot = await asyncio.wait_for(
                click_join_button(COOKIE, group_id), timeout=145
            )
            encoded = base64.b64encode(screenshot).decode("ascii") if screenshot else None
            return web.json_response({"outcome": outcome, "screenshot": encoded})
        except asyncio.TimeoutError:
            raise web.HTTPGatewayTimeout(text="Browser operation timed out")
        except Exception:
            log.exception("Browser join failed for group %s", group_id)
            raise web.HTTPBadGateway(text="Browser operation failed")


async def cleanup_browser(_app):
    await close_browser_runtime()


def main():
    app = web.Application(middlewares=[auth_middleware], client_max_size=1024 * 1024)
    app.on_cleanup.append(cleanup_browser)
    app.router.add_get("/health", health)
    app.router.add_post("/join", join)
    web.run_app(app, host="0.0.0.0", port=int(os.getenv("PORT", "10000")))


if __name__ == "__main__":
    main()
