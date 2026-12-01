"""Playwright fallback for normal Roblox community joins.

Roblox keeps navigation busy with background scripts, so we commit the
navigation and then poll the live DOM (through one reused CDP session) until
the page actually shows something decisive: a Join button, an already-member
state, a login wall, or a security challenge. Screenshots are only taken after
that wait. The full Roblox page is allowed to load normally. We wait up to 60 seconds
for the real Join control or another decisive page state.
CAPTCHA and security challenges are never solved or bypassed.
"""
import base64
import asyncio
import logging
import os
import re
import time

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

from roblox_asset_cache import RobloxAssetCache

log = logging.getLogger(__name__)
JOIN_PATTERN = re.compile(r"^\s*join(?:\s+(?:community|group))?\s*$", re.I)
ALREADY_PATTERN = re.compile(r"already\s+(a\s+)?member|leave\s+(community|group)", re.I)
PENDING_PATTERN = re.compile(r"pending|request sent|awaiting approval", re.I)

NAV_TIMEOUT_MS = 30000        # waiting for the navigation to commit
PAGE_READY_TIMEOUT = 60.0     # give Roblox a full minute to render the community UI
POST_CLICK_TIMEOUT = 8.0      # waiting for the page to react to the click
POLL_INTERVAL = 0.4

_STATE_JS = r"""(() => {
  const body = document.body ? document.body.innerText : '';
  const visible = el => {
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const joinRe = /^\s*join(?:\s+(?:community|group))?\s*$/i;
  const controls = [...document.querySelectorAll('button,[role=button],a')];
  const label = x => (x.innerText || x.getAttribute('aria-label') || '').trim();
  return {
    body: body.slice(0, 12000),
    bodyLength: body.length,
    iframes: [...document.querySelectorAll('iframe')].map(x => x.src || ''),
    ready: document.readyState,
    title: document.title,
    url: location.href,
    joinReady: controls.some(x => joinRe.test(label(x)) && visible(x)
      && !x.disabled && x.getAttribute('aria-disabled') !== 'true'),
    joinText: controls.map(label).filter(x => /join|member|request/i.test(x)).slice(0, 20)
  };
})()"""



# One Chromium process is reused for the lifetime of this service. Each join gets
# a fresh isolated context, so cookies/storage do not leak between operations.
_playwright = None
_browser = None
_runtime_lock = asyncio.Lock()
_operation_lock = asyncio.Lock()


async def _get_browser():
    global _playwright, _browser
    async with _runtime_lock:
        if _browser is not None and _browser.is_connected():
            return _browser
        if _playwright is None:
            _playwright = await async_playwright().start()
        _browser = await _playwright.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-background-networking",
                "--disable-component-update",
                "--disable-sync",
                "--disable-extensions",
                "--disable-default-apps",
                "--no-first-run",
                "--metrics-recording-only",
            ],
        )
        log.info("Started reusable Roblox Chromium process")
        return _browser


async def close_browser_runtime():
    """Close the shared browser cleanly during service shutdown."""
    global _playwright, _browser
    async with _runtime_lock:
        if _browser is not None:
            try:
                await _browser.close()
            except Exception:
                log.debug("Error closing shared Chromium", exc_info=True)
            _browser = None
        if _playwright is not None:
            try:
                await _playwright.stop()
            except Exception:
                log.debug("Error stopping Playwright", exc_info=True)
            _playwright = None


def _chromium_rss_mb() -> int:
    """Best-effort sum of Chromium process RSS from Linux /proc, without psutil."""
    total_kb = 0
    try:
        for entry in os.scandir("/proc"):
            if not entry.name.isdigit():
                continue
            try:
                with open(f"/proc/{entry.name}/cmdline", "rb") as handle:
                    command = handle.read().lower()
                if b"chromium" not in command and b"chrome" not in command:
                    continue
                with open(f"/proc/{entry.name}/status", encoding="utf-8") as handle:
                    for line in handle:
                        if line.startswith("VmRSS:"):
                            total_kb += int(line.split()[1])
                            break
            except (FileNotFoundError, PermissionError, ProcessLookupError, ValueError):
                continue
    except OSError:
        return 0
    return total_kb // 1024


async def _log_browser_memory(group_id: int):
    peak = 0
    try:
        while True:
            current = _chromium_rss_mb()
            peak = max(peak, current)
            log.info("Roblox Chromium memory: group=%s rss_mb=%s peak_mb=%s",
                     group_id, current, peak)
            await asyncio.sleep(5)
    except asyncio.CancelledError:
        log.info("Roblox Chromium memory summary: group=%s peak_rss_mb=%s", group_id, peak)
        raise


def _is_challenge(body: str, iframe_urls: list[str], page_url: str = "", title: str = "") -> bool:
    text = " ".join((body or "", page_url or "", title or "")).lower()
    markers = (
        "captcha", "verify you are human", "security check",
        "complete the challenge", "arkose", "unusual activity",
        "verify your identity", "robot check", "are you a robot",
    )
    return any(marker in text for marker in markers) or any(
        any(token in (url or "").lower() for token in ("arkoselabs", "captcha", "funcaptcha"))
        for url in iframe_urls
    )


async def _cdp_evaluate(cdp, expression: str):
    """Read renderer state through CDP, avoiding Playwright's page/font lifecycle waits."""
    result = await asyncio.wait_for(
        cdp.send("Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": False,
        }),
        timeout=5,
    )
    return (result.get("result") or {}).get("value")


async def _page_state(cdp) -> dict:
    """Snapshot of the live page; empty dict if the renderer isn't ready to answer yet."""
    if cdp is None:
        return {}
    try:
        return await _cdp_evaluate(cdp, _STATE_JS) or {}
    except Exception as exc:
        log.debug("Roblox DOM snapshot not available yet: %s", exc)
        return {}


async def _screenshot(cdp) -> bytes | None:
    """Capture via Chrome DevTools directly; this skips Playwright's font-ready wait."""
    if cdp is None:
        return None
    for attempt in range(2):
        try:
            result = await asyncio.wait_for(
                cdp.send("Page.captureScreenshot", {
                    "format": "png",
                    "fromSurface": True,
                    "captureBeyondViewport": False,
                }),
                timeout=10,
            )
            data = result.get("data")
            if data:
                return base64.b64decode(data)
        except Exception as exc:
            log.warning("Could not capture Roblox CDP viewport screenshot (attempt %s/2): %s", attempt + 1, exc)
        await asyncio.sleep(0.5)
    return None


async def _wait_for_page(cdp, group_id: int, started: float) -> tuple[str, dict]:
    """Poll the real page until it shows something decisive.

    Returns (kind, state) where kind is one of: join, already, login,
    challenge, timeout (no decisive state appeared within 60 seconds).
    """
    deadline = time.monotonic() + PAGE_READY_TIMEOUT
    streak_kind, streak = None, 0
    last_log = 0.0
    state: dict = {}

    while time.monotonic() < deadline:
        s = await _page_state(cdp)
        now = time.monotonic()
        if s:
            state = s
            body = s.get("body", "")
            if _is_challenge(body, s.get("iframes", []), s.get("url", ""), s.get("title", "")):
                return "challenge", state
            if s.get("joinReady"):
                return "join", state

            lower = body.lower()
            kind = None
            if ALREADY_PATTERN.search(body):
                kind = "already"
            elif "log in" in lower and "sign up" in lower:
                kind = "login"
            if kind:
                streak = streak + 1 if kind == streak_kind else 1
                streak_kind = kind
                if streak >= 2:  # avoid reacting to a single transient render
                    return kind, state
            else:
                streak_kind, streak = None, 0

            length = s.get("bodyLength", 0)

            if now - last_log >= 5:
                last_log = now
                log.info(
                    "Roblox page waiting for group %s: elapsed_ms=%s ready=%s text_len=%s controls=%s",
                    group_id, round((now - started) * 1000), s.get("ready"), length, s.get("joinText"),
                )
        await asyncio.sleep(POLL_INTERVAL)
    return "timeout", state


async def _wait_after_click(cdp) -> str:
    """Wait for the page to react to the Join click instead of a fixed delay."""
    start = time.monotonic()
    while time.monotonic() - start < POST_CLICK_TIMEOUT:
        await asyncio.sleep(POLL_INTERVAL)
        s = await _page_state(cdp)
        if not s:
            continue
        body = s.get("body", "")
        if _is_challenge(body, s.get("iframes", []), s.get("url", ""), s.get("title", "")):
            return "challenge"
        if PENDING_PATTERN.search(body):
            return "pending"
        if ALREADY_PATTERN.search(body):
            return "already"
        if not s.get("joinReady") and time.monotonic() - start >= 1.5:
            break  # Join button is gone and nothing else matched; membership is verified by API
    return "clicked"


async def _find_join_target(page):
    """Locate the Join control. The poll already saw it, so short waits are enough."""
    role_button = page.get_by_role("button", name=JOIN_PATTERN)
    try:
        await role_button.first.wait_for(state="visible", timeout=5000)
        if await role_button.first.is_enabled():
            return role_button.first
    except PlaywrightTimeoutError:
        pass

    text_matches = page.get_by_text(JOIN_PATTERN)
    try:
        await text_matches.first.wait_for(state="visible", timeout=3000)
    except PlaywrightTimeoutError:
        return None

    for index in range(min(await text_matches.count(), 8)):
        label = text_matches.nth(index)
        if not await label.is_visible():
            continue
        control = label.locator(
            "xpath=ancestor-or-self::*[self::button or @role='button' or self::a][1]"
        )
        if await control.count():
            candidate = control.first
            if await candidate.is_visible() and await candidate.is_enabled():
                return candidate
        return label
    return None


async def click_join_button(cookie: str, group_id: int) -> tuple[str, bytes | None]:
    """Return the browser result and an optional screenshot for the Discord response.

    Results: login_required, challenge, already, pending, clicked,
    not_found (page loaded but no Join button), timeout (page never became usable).
    """
    if not cookie:
        return "login_required", None

    # Serialize joins on small Render instances: simultaneous Chromium contexts
    # can exceed the 512 MB memory limit even when each individual page is healthy.
    async with _operation_lock:
        browser = await _get_browser()
        page = None
        context = None
        cdp = None
        memory_task = asyncio.create_task(_log_browser_memory(group_id))
        asset_cache = RobloxAssetCache()
        try:
            context = await browser.new_context(
                viewport={"width": 1024, "height": 768},
                user_agent=(
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
            )
            await context.add_cookies([{
                "name": ".ROBLOSECURITY",
                "value": cookie,
                "domain": ".roblox.com",
                "path": "/",
                "httpOnly": True,
                "secure": True,
                "sameSite": "Lax",
            }])
            await asset_cache.start()
            block_images = os.getenv("ROBLOX_BLOCK_IMAGES", "true").lower() in ("1", "true", "yes", "on")
            block_media = os.getenv("ROBLOX_BLOCK_MEDIA", "true").lower() in ("1", "true", "yes", "on")

            async def route_request(route):
                resource_type = route.request.resource_type
                if (block_images and resource_type == "image") or (block_media and resource_type == "media"):
                    await route.abort()
                    return
                await asset_cache.handle(route)

            await context.route("**/*", route_request)
            page = await context.new_page()
            cdp = await context.new_cdp_session(page)
            await cdp.send("Page.enable")
            url = f"https://www.roblox.com/communities/{int(group_id)}"
            started = time.monotonic()

            def on_request_failed(request):
                if "roblox.com" in request.url:
                    log.warning(
                        "Roblox request failed: method=%s url=%s error=%s",
                        request.method, request.url.split("?", 1)[0], request.failure,
                    )

            def on_response(response):
                if response.status >= 400 and "roblox.com" in response.url:
                    log.warning(
                        "Roblox response error: status=%s url=%s",
                        response.status, response.url.split("?", 1)[0],
                    )

            page.on("requestfailed", on_request_failed)
            page.on("response", on_response)
            log.info("Roblox browser opening community page for group %s", group_id)

            # 'commit' waits only for the response/navigation commit. Roblox's
            # background requests must not hold up the entire navigation promise.
            response = await page.goto(url, wait_until="commit", timeout=NAV_TIMEOUT_MS)
            log.info(
                "Roblox navigation committed for group %s: status=%s elapsed_ms=%s",
                group_id, response.status if response else "none",
                round((time.monotonic() - started) * 1000),
            )

            # Wait for the actual page content, not a fixed delay.
            kind, state = await _wait_for_page(cdp, group_id, started)
            log.info(
                "Roblox page wait finished for group %s: result=%s elapsed_ms=%s ready=%s text_len=%s title=%r",
                group_id, kind, round((time.monotonic() - started) * 1000),
                state.get("ready"), state.get("bodyLength"), state.get("title"),
            )

            if kind == "challenge":
                return "challenge", await _screenshot(cdp)
            if kind == "login":
                return "login_required", await _screenshot(cdp)
            if kind == "already":
                return "already", await _screenshot(cdp)
            if kind == "timeout":
                return "timeout", await _screenshot(cdp)

            target = await _find_join_target(page)
            if target is None:
                log.warning("Join control seen in DOM but not clickable for group %s", group_id)
                return "not_found", await _screenshot(cdp)

            try:
                await target.click(timeout=12000)
            except PlaywrightTimeoutError:
                log.warning("Join click timed out for group %s; retrying with force", group_id)
                await target.click(timeout=4000, force=True)

            outcome = await _wait_after_click(cdp)
            log.info(
                "Roblox Join click completed for group %s: outcome=%s elapsed_ms=%s; membership will be verified by API",
                group_id, outcome, round((time.monotonic() - started) * 1000),
            )
            return outcome, await _screenshot(cdp)

        except PlaywrightTimeoutError as exc:
            log.warning("Roblox browser timed out for group %s: %s", group_id, exc)
            return "timeout", await _screenshot(cdp)
        except Exception:
            log.exception("Unexpected Roblox browser failure for group %s", group_id)
            return "not_found", await _screenshot(cdp)
        finally:
            log.info("Roblox asset cache stats for group %s: %s", group_id, asset_cache.stats())
            try:
                await asset_cache.close()
            finally:
                try:
                    if context is not None:
                        await context.close()
                finally:
                    memory_task.cancel()
                    try:
                        await memory_task
                    except asyncio.CancelledError:
                        pass
