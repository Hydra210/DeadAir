"""Lightweight Playwright fallback for normal Roblox community joins.

Uses the visible Join control only. CAPTCHA and security challenges are never
solved or bypassed. Keep this path intentionally lean: no per-request event
logging, resource dumps, or long UI-hydration polling.
"""
import logging
import re

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

log = logging.getLogger(__name__)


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
            log.info("Roblox browser opening community page for group %s", group_id)

            # Match the original fast path: wait for DOMContentLoaded, then allow
            # Roblox a short fixed hydration window instead of polling for up to 35s.
            navigation_started = __import__("time").monotonic()
            response = await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(2500)
            log.info(
                "Roblox page loaded for group %s: status=%s elapsed_ms=%s",
                group_id,
                response.status if response else "none",
                round((__import__("time").monotonic() - navigation_started) * 1000),
            )

            body, iframe_urls = await _page_state(page)
            page_url = page.url
            title = await page.title()

            if _is_challenge(body, iframe_urls, page_url, title):
                return "challenge", await _screenshot(page)

            if "log in" in body.lower() and "sign up" in body.lower():
                return "login_required", await _screenshot(page)

            if re.search(r"already\\s+(a\\s+)?member|leave\\s+(community|group)", body, re.I):
                return "already", None

            join_pattern = re.compile(
                r"^\\s*join(?:\\s+(?:community|group))?\\s*$", re.I
            )
            join_button = page.get_by_role("button", name=join_pattern)
            if await join_button.count() == 0:
                join_button = page.locator("button, [role='button'], a").filter(
                    has_text=join_pattern
                )

            target = None
            for index in range(await join_button.count()):
                candidate = join_button.nth(index)
                if await candidate.is_visible() and await candidate.is_enabled():
                    target = candidate
                    break

            if target is None:
                log.warning("No visible Join control found for Roblox group %s", group_id)
                return "not_found", await _screenshot(page)

            await target.click(timeout=12000)
            await page.wait_for_timeout(2500)
            body_after, iframe_urls_after = await _page_state(page)
            title_after = await page.title()

            if _is_challenge(body_after, iframe_urls_after, page.url, title_after):
                return "challenge", await _screenshot(page)
            if re.search(r"pending|request sent|awaiting approval", body_after, re.I):
                return "pending", None
            if re.search(r"already\\s+(a\\s+)?member|leave\\s+(community|group)", body_after, re.I):
                return "already", None

            log.info("Roblox Join click completed for group %s; membership will be verified by API", group_id)
            return "clicked", await _screenshot(page)

        except PlaywrightTimeoutError:
            log.exception("Roblox browser timed out while loading or interacting with group %s", group_id)
            try:
                return "not_found", await _screenshot(page)
            except Exception:
                return "not_found", None
        finally:
            await browser.close()
