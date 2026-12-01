"""Browser fallback for Roblox group joins with page-load diagnostics.

The normal Roblox Join control is used only when it is present. CAPTCHA and
security challenges are never solved or bypassed.
"""
import logging
import re
from urllib.parse import urlsplit

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

log = logging.getLogger(__name__)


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


def _safe_url(url: str) -> str:
    """Log host/path only; omit query strings and fragments."""
    parsed = urlsplit(url)
    return f"{parsed.netloc}{parsed.path}"


async def _page_state(page):
    body = await page.locator("body").inner_text(timeout=10000)
    iframe_urls = await page.locator("iframe").evaluate_all(
        "(frames) => frames.map((frame) => frame.src || '')"
    )
    return body, iframe_urls, page.url, await page.title()


async def _screenshot(page) -> bytes:
    return await page.screenshot(full_page=True, type="png", animations="disabled")


async def click_join_button(cookie: str, group_id: int) -> tuple[str, bytes | None]:
    """Return (status, screenshot). Screenshots accompany blocked/ambiguous states."""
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

            def on_response(response):
                if response.status >= 400 and "roblox.com" in (urlsplit(response.url).hostname or ""):
                    log.warning(
                        "Roblox browser HTTP %s %s",
                        response.status, _safe_url(response.url),
                    )

            def on_request_failed(request):
                if "roblox.com" in (urlsplit(request.url).hostname or ""):
                    log.warning(
                        "Roblox browser request failed %s: %s",
                        _safe_url(request.url), request.failure or "unknown",
                    )

            def on_console(message):
                if message.type == "error":
                    log.warning("Roblox browser console error: %s", message.text[:400])

            def on_page_error(error):
                log.warning("Roblox browser page error: %s", str(error)[:400])

            page.on("response", on_response)
            page.on("requestfailed", on_request_failed)
            page.on("console", on_console)
            page.on("pageerror", on_page_error)

            url = f"https://www.roblox.com/communities/{int(group_id)}"
            log.info("Roblox browser opening community page for group %s", group_id)
            response = await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            log.info(
                "Roblox community document response group %s: status=%s final_url=%s",
                group_id, response.status if response else "none", _safe_url(page.url),
            )

            # Roblox hydrates the community details asynchronously. Wait for a
            # real Join/member control instead of screenshotting skeleton loaders.
            join_button = page.get_by_role(
                "button", name=re.compile(r"^\\s*join(?:\\s+(?:community|group))?\\s*$", re.I)
            )
            member_marker = page.get_by_text(
                re.compile(r"already\\s+(a\\s+)?member|leave\\s+(community|group)", re.I)
            )
            try:
                await page.wait_for_function(
                    """() => {
                        const text = (document.body?.innerText || '').toLowerCase();
                        const hasJoin = [...document.querySelectorAll('button,[role="button"]')]
                            .some(el => /^\\s*join(?:\\s+(?:community|group))?\\s*$/i.test(el.innerText || el.getAttribute('aria-label') || ''));
                        const hasMember = /already\\s+(a\\s+)?member|leave\\s+(community|group)/i.test(text);
                        const hasChallenge = /captcha|verify you are human|security check|complete the challenge|unusual activity/i.test(text);
                        return hasJoin || hasMember || hasChallenge;
                    }""",
                    timeout=20000,
                )
            except PlaywrightTimeoutError:
                log.warning("Roblox community UI did not expose Join/member/challenge state within 20s for group %s", group_id)

            await page.wait_for_timeout(1500)
            body, iframe_urls, page_url, title = await _page_state(page)
            log.info(
                "Roblox page state group %s: title=%r url=%s body_chars=%s iframe_count=%s join_buttons=%s",
                group_id, title[:120], _safe_url(page_url), len(body), len(iframe_urls),
                await join_button.count(),
            )

            if _is_challenge(body, iframe_urls, page_url, title):
                return "challenge", await _screenshot(page)

            if "log in" in body.lower() and "sign up" in body.lower():
                return "login_required", await _screenshot(page)

            if re.search(r"already\\s+(a\\s+)?member|leave\\s+(community|group)", body, re.I):
                return "already", None

            if await join_button.count() == 0:
                # The API already challenged the request. Preserve the page state
                # and diagnostic logs instead of treating skeletons as a CAPTCHA.
                return "challenge", await _screenshot(page)

            await join_button.first.click(timeout=12000)
            await page.wait_for_timeout(3000)

            body, iframe_urls, page_url, title = await _page_state(page)
            if _is_challenge(body, iframe_urls, page_url, title):
                return "challenge", await _screenshot(page)
            if re.search(r"pending|request sent|awaiting approval", body, re.I):
                return "pending", None
            if re.search(r"already\\s+(a\\s+)?member|leave\\s+(community|group)", body, re.I):
                return "already", None

            return "challenge", await _screenshot(page)
        except PlaywrightTimeoutError:
            log.exception("Roblox browser timed out while loading group %s", group_id)
            try:
                return "challenge", await _screenshot(page)
            except Exception:
                return "challenge", None
        finally:
            await browser.close()
