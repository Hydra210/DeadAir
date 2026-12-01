"""Playwright fallback for normal Roblox community joins.

Waits for the actual Join control instead of assuming the page is ready after a
fixed delay. CAPTCHA and security challenges are never solved or bypassed.
"""
import logging
import re
import time

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

log = logging.getLogger(__name__)

JOIN_PATTERN = re.compile(r"^\s*join(?:\s+(?:community|group))?\s*$", re.I)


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


async def _page_state(page):
    body = await page.locator("body").inner_text(timeout=10000)
    iframe_urls = await page.locator("iframe").evaluate_all(
        "(frames) => frames.map((frame) => frame.src || '')"
    )
    return body, iframe_urls


async def _screenshot(page) -> bytes | None:
    try:
        return await page.screenshot(full_page=True, type="png", animations="disabled", timeout=10000)
    except Exception:
        log.exception("Could not capture final Roblox page screenshot")
        return None


async def _find_join_target(page):
    """Wait specifically for Join; the communities sidebar is unrelated and may lazy-load."""
    role_button = page.get_by_role("button", name=JOIN_PATTERN)
    try:
        await role_button.first.wait_for(state="visible", timeout=15000)
        if await role_button.first.is_enabled():
            return role_button.first
    except PlaywrightTimeoutError:
        pass

    # Roblox sometimes renders the label inside a custom wrapper whose accessible
    # role/name is missing. Find exact visible Join text and climb to its control.
    text_matches = page.get_by_text(JOIN_PATTERN)
    try:
        await text_matches.first.wait_for(state="visible", timeout=2500)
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
        # Clicking the exact visible label is a safe final fallback: Playwright
        # still checks that it is visible, stable, enabled, and receives events.
        return label
    return None


async def click_join_button(cookie: str, group_id: int) -> tuple[str, bytes | None]:
    """Return the browser result and an optional screenshot for the Discord response."""
    if not cookie:
        return "login_required", None

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        )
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
            page = await context.new_page()
            url = f"https://www.roblox.com/communities/{int(group_id)}"
            started = time.monotonic()

            # Keep failure-only network diagnostics. Never log cookies, headers,
            # response bodies, or query strings.
            def on_request_failed(request):
                if "roblox.com" in request.url:
                    log.warning(
                        "Roblox request failed: method=%s url=%s error=%s",
                        request.method, request.url.split("?", 1)[0],
                        request.failure,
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

            response = await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            log.info(
                "Roblox DOM ready for group %s: status=%s elapsed_ms=%s",
                group_id, response.status if response else "none",
                round((time.monotonic() - started) * 1000),
            )

            # First detect auth/challenge states, then wait for the one control we
            # actually need. Do not wait for networkidle or the unrelated sidebar.
            body, iframe_urls = await _page_state(page)
            if _is_challenge(body, iframe_urls, page.url, await page.title()):
                return "challenge", await _screenshot(page)
            if "log in" in body.lower() and "sign up" in body.lower():
                return "login_required", await _screenshot(page)
            if re.search(r"already\s+(a\s+)?member|leave\s+(community|group)", body, re.I):
                return "already", None

            target = await _find_join_target(page)
            if target is None:
                log.warning(
                    "Join control did not render for group %s within targeted wait; "
                    "ready_state=%s title=%r url=%s",
                    group_id, await page.evaluate("document.readyState"),
                    await page.title(), page.url,
                )
                return "not_found", await _screenshot(page)

            await target.click(timeout=12000)
            await page.wait_for_timeout(1800)
            body_after, iframe_urls_after = await _page_state(page)
            title_after = await page.title()

            if _is_challenge(body_after, iframe_urls_after, page.url, title_after):
                return "challenge", await _screenshot(page)
            if re.search(r"pending|request sent|awaiting approval", body_after, re.I):
                return "pending", None
            if re.search(r"already\s+(a\s+)?member|leave\s+(community|group)", body_after, re.I):
                return "already", None

            log.info(
                "Roblox Join click completed for group %s; elapsed_ms=%s; "
                "membership will be verified by API",
                group_id, round((time.monotonic() - started) * 1000),
            )
            return "clicked", await _screenshot(page)

        except PlaywrightTimeoutError:
            log.exception("Roblox browser timed out while loading or interacting with group %s", group_id)
            try:
                return "not_found", await _screenshot(page)
            except Exception:
                return "not_found", None
        finally:
            await browser.close()
