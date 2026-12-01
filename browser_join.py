"""Playwright fallback for normal Roblox community joins.

Roblox keeps navigation busy with background scripts, so we commit the
navigation and then poll the live DOM (through one reused CDP session) until
the page actually shows something decisive: a Join button, an already-member
state, a login wall, or a security challenge. Screenshots are only taken after
that wait. Non-essential resources (fonts, media, images, telemetry) are
blocked so the page gets to a usable state much faster.
CAPTCHA and security challenges are never solved or bypassed.
"""
import base64
import asyncio
import logging
import re
import time

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

log = logging.getLogger(__name__)
JOIN_PATTERN = re.compile(r"^\s*join(?:\s+(?:community|group))?\s*$", re.I)
ALREADY_PATTERN = re.compile(r"already\s+(a\s+)?member|leave\s+(community|group)", re.I)
PENDING_PATTERN = re.compile(r"pending|request sent|awaiting approval", re.I)

NAV_TIMEOUT_MS = 30000        # waiting for the navigation to commit
PAGE_READY_TIMEOUT = 45.0     # waiting for the Join button / page state to appear
SETTLE_SECONDS = 8.0          # fully loaded + unchanged this long + no Join => give up early
POST_CLICK_TIMEOUT = 8.0      # waiting for the page to react to the click
POLL_INTERVAL = 0.4

# Page content does not need these to show the Join button; blocking them is the
# biggest speed-up. Set BLOCK_IMAGES = False if you want thumbnails in screenshots.
BLOCK_IMAGES = True
BLOCKED_TYPES = {"font", "media"} | ({"image"} if BLOCK_IMAGES else set())
BLOCKED_URL_PARTS = (
    "google-analytics", "googletagmanager", "doubleclick", "googlesyndication",
    "facebook.net", "scorecardresearch", "hotjar", "ecsv2.roblox.com", "metrics.roblox.com",
)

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


async def _route_handler(route):
    request = route.request
    if request.resource_type in BLOCKED_TYPES or any(p in request.url for p in BLOCKED_URL_PARTS):
        await route.abort()
    else:
        await route.continue_()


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

    Returns (kind, state) where kind is one of: join, already, login, challenge,
    settled (fully loaded, no Join control), timeout (never became decisive).
    """
    deadline = time.monotonic() + PAGE_READY_TIMEOUT
    streak_kind, streak = None, 0
    last_len, stable_since = -1, None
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
            if s.get("ready") == "complete" and length > 200 and length == last_len:
                stable_since = stable_since or now
                if now - stable_since >= SETTLE_SECONDS:
                    return "settled", state
            else:
                stable_since = None
            last_len = length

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

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        )
        page = None
        cdp = None
        try:
            context = await browser.new_context(
                viewport={"width": 1365, "height": 900},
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
            await context.route("**/*", _route_handler)
            page = await context.new_page()
            cdp = await context.new_cdp_session(page)
            await cdp.send("Page.enable")
            url = f"https://www.roblox.com/communities/{int(group_id)}"
            started = time.monotonic()

            def on_request_failed(request):
                if "roblox.com" in request.url and request.resource_type not in BLOCKED_TYPES:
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
            if kind == "settled":
                log.warning("Join control not found for group %s; page fully loaded url=%s", group_id, state.get("url"))
                return "not_found", await _screenshot(cdp)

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
            await browser.close()
