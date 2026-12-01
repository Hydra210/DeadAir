"""Browser fallback for Roblox group joins.

Uses the authenticated account's existing .ROBLOSECURITY cookie to load the
normal group page and click its visible Join button. It deliberately stops
when Roblox presents a CAPTCHA or security challenge.
"""
import re

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError


def _is_challenge(body: str, iframe_urls: list[str]) -> bool:
    text = (body or "").lower()
    markers = (
        "captcha",
        "verify you are human",
        "security check",
        "complete the challenge",
        "arkose",
        "unusual activity",
    )
    return any(marker in text for marker in markers) or any(
        "arkoselabs" in url.lower() or "captcha" in url.lower() for url in iframe_urls
    )


async def click_join_button(cookie: str, group_id: int) -> tuple[str, bytes | None]:
    """Return (status, screenshot); screenshot is populated only for a CAPTCHA/security challenge."""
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
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(2500)

            body = await page.locator("body").inner_text(timeout=10000)
            iframe_urls = await page.locator("iframe").evaluate_all(
                "(frames) => frames.map((frame) => frame.src || '')"
            )
            if _is_challenge(body, iframe_urls):
                screenshot = await page.screenshot(full_page=True, type="png")
                return "challenge", screenshot

            if "log in" in body.lower() and "sign up" in body.lower():
                return "login_required", None

            if re.search(r"already\s+(a\s+)?member|leave\s+(community|group)", body, re.I):
                return "already", None

            # Click the actual visible button in Roblox's page UI. Locator.click()
            # uses the browser pointer and waits for the element to be actionable.
            join_button = page.get_by_role("button", name=re.compile(r"^\s*join(?:\s+(?:community|group))?\s*$", re.I))
            if await join_button.count() == 0:
                join_button = page.get_by_text(
                    re.compile(r"^\s*join(?:\s+(?:community|group))?\s*$", re.I)
                )
            if await join_button.count() == 0:
                return "no_button", None

            await join_button.first.click(timeout=12000)
            await page.wait_for_timeout(2500)

            body_after = await page.locator("body").inner_text(timeout=10000)
            iframe_urls_after = await page.locator("iframe").evaluate_all(
                "(frames) => frames.map((frame) => frame.src || '')"
            )
            if _is_challenge(body_after, iframe_urls_after):
                screenshot = await page.screenshot(full_page=True, type="png")
                return "challenge", screenshot
            if re.search(r"pending|request sent|awaiting approval", body_after, re.I):
                return "pending", None
            return "clicked", None
        except PlaywrightTimeoutError:
            return "no_button", None
        finally:
            await browser.close()
