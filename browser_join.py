"""Browser fallback for Roblox group joins.

Uses the authenticated account's existing .ROBLOSECURITY cookie to load the
normal group page and click its visible Join button. It never solves or
bypasses a CAPTCHA/security challenge. When Roblox blocks or obscures the
join flow, it returns a screenshot so the caller can show what Roblox rendered.
"""
import re

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError


def _is_challenge(body: str, iframe_urls: list[str], page_url: str, title: str) -> bool:
    text = (body or "").lower()
    markers = (
        "captcha", "verify you are human", "security check",
        "complete the challenge", "arkose", "unusual activity",
        "verify your identity", "robot check", "are you a robot",
    )
    combined = " ".join([text, (page_url or "").lower(), (title or "").lower()])
    return any(marker in combined for marker in markers) or any(
        any(token in (url or "").lower() for token in ("arkoselabs", "captcha", "funcaptcha"))
        for url in iframe_urls
    )


async def _page_state(page):
    body = await page.locator("body").inner_text(timeout=10000)
    iframe_urls = await page.locator("iframe").evaluate_all(
        "(frames) => frames.map((frame) => frame.src || '')"
    )
    return body, iframe_urls, page.url, await page.title()


async def _screenshot(page) -> bytes:
    return await page.screenshot(full_page=True, type="png", animations="disabled")


async def click_join_button(cookie: str, group_id: int) -> tuple[str, bytes | None]:
    """Return (status, screenshot). Screenshots accompany challenge/blocked states."""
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
                "name": ".ROBLOSECURITY", "value": cookie,
                "domain": ".roblox.com", "path": "/",
                "httpOnly": True, "secure": True, "sameSite": "Lax",
            }])
            page = await context.new_page()
            url = f"https://www.roblox.com/communities/{int(group_id)}"
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(3500)

            body, iframe_urls, page_url, title = await _page_state(page)
            if _is_challenge(body, iframe_urls, page_url, title):
                return "challenge", await _screenshot(page)

            if "log in" in body.lower() and "sign up" in body.lower():
                return "login_required", await _screenshot(page)

            if re.search(r"already\s+(a\s+)?member|leave\s+(community|group)", body, re.I):
                return "already", None

            join_button = page.get_by_role(
                "button", name=re.compile(r"^\s*join(?:\s+(?:community|group))?\s*$", re.I)
            )
            if await join_button.count() == 0:
                join_button = page.get_by_text(
                    re.compile(r"^\s*join(?:\s+(?:community|group))?\s*$", re.I)
                )
            if await join_button.count() == 0:
                # The API already reported a challenge. If the normal page does
                # not expose its Join control, capture the page for diagnosis.
                return "challenge", await _screenshot(page)

            await join_button.first.click(timeout=12000)
            await page.wait_for_timeout(3000)

            body, iframe_urls, page_url, title = await _page_state(page)
            if _is_challenge(body, iframe_urls, page_url, title):
                return "challenge", await _screenshot(page)
            if re.search(r"pending|request sent|awaiting approval", body, re.I):
                return "pending", None
            if re.search(r"already\s+(a\s+)?member|leave\s+(community|group)", body, re.I):
                return "already", None

            # Don't silently discard an ambiguous result: send the rendered page.
            return "challenge", await _screenshot(page)
        except PlaywrightTimeoutError:
            try:
                return "challenge", await _screenshot(page)
            except Exception:
                return "challenge", None
        finally:
            await browser.close()
