"""Playwright fallback for normal Roblox community joins.

Roblox may keep navigation open while background scripts run. Commit-level
navigation plus bounded DOM/control waits avoids treating that as a page failure.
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


async def _cdp_evaluate(page, expression: str):
    """Read renderer state through CDP, avoiding Playwright's page/font lifecycle waits."""
    session = await page.context.new_cdp_session(page)
    try:
        result = await asyncio.wait_for(
            session.send("Runtime.evaluate", {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": False,
            }),
            timeout=5,
        )
        return (result.get("result") or {}).get("value")
    finally:
        await session.detach()


async def _page_state(page):
    expression = """(() => ({
      body: document.body ? document.body.innerText.slice(0, 12000) : '',
      iframes: [...document.querySelectorAll('iframe')].map(x => x.src || ''),
      ready: document.readyState,
      title: document.title,
      htmlLength: document.documentElement?.outerHTML?.length || 0,
      joinText: [...document.querySelectorAll('button,[role=button],a')]
        .map(x => (x.innerText || x.getAttribute('aria-label') || '').trim())
        .filter(x => /join|member|request/i.test(x)).slice(0, 30),
      scripts: document.scripts.length,
      resourceCount: performance.getEntriesByType('resource').length
    }))()"""
    try:
        state = await _cdp_evaluate(page, expression) or {}
        log.info(
            "Roblox DOM snapshot: ready=%s html_length=%s scripts=%s resources=%s controls=%s",
            state.get("ready"), state.get("htmlLength"), state.get("scripts"),
            state.get("resourceCount"), state.get("joinText"),
        )
        return state.get("body", ""), state.get("iframes", [])
    except Exception as exc:
        log.warning("Could not inspect Roblox DOM through CDP: %s", exc)
        return "", []


async def _screenshot(page) -> bytes | None:
    """Capture via Chrome DevTools directly; this skips Playwright's font-ready wait."""
    session = None
    try:
        session = await page.context.new_cdp_session(page)
        await asyncio.wait_for(session.send("Page.enable"), timeout=3)
        result = await asyncio.wait_for(
            session.send("Page.captureScreenshot", {
                "format": "png",
                "fromSurface": True,
                "captureBeyondViewport": False,
            }),
            timeout=8,
        )
        data = result.get("data")
        return base64.b64decode(data) if data else None
    except Exception as exc:
        log.warning("Could not capture Roblox CDP viewport screenshot: %s", exc)
        return None
    finally:
        if session:
            try:
                await session.detach()
            except Exception:
                pass


async def _find_join_target(page):
    """Wait for Join only; the joined-groups sidebar is a separate lazy component."""
    role_button = page.get_by_role("button", name=JOIN_PATTERN)
    try:
        await role_button.first.wait_for(state="visible", timeout=12000)
        if await role_button.first.is_enabled():
            return role_button.first
    except PlaywrightTimeoutError:
        pass

    text_matches = page.get_by_text(JOIN_PATTERN)
    try:
        await text_matches.first.wait_for(state="visible", timeout=4000)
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
    """Return the browser result and an optional screenshot for the Discord response."""
    if not cookie:
        return "login_required", None

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        )
        page = None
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
            response = await page.goto(url, wait_until="commit", timeout=25000)
            log.info(
                "Roblox navigation committed for group %s: status=%s elapsed_ms=%s",
                group_id, response.status if response else "none",
                round((time.monotonic() - started) * 1000),
            )
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=5000)
            except PlaywrightTimeoutError:
                log.warning("Roblox DOMContentLoaded still pending for group %s; inspecting live page", group_id)

            body, iframe_urls = await _page_state(page)
            try:
                title = await _cdp_evaluate(page, "document.title") or ""
            except Exception:
                title = ""
            if _is_challenge(body, iframe_urls, page.url, title):
                return "challenge", await _screenshot(page)
            if "log in" in body.lower() and "sign up" in body.lower():
                return "login_required", await _screenshot(page)
            if re.search(r"already\s+(a\s+)?member|leave\s+(community|group)", body, re.I):
                return "already", await _screenshot(page)

            target = await _find_join_target(page)
            if target is None:
                try:
                    ready_state = await _cdp_evaluate(page, "document.readyState")
                except Exception:
                    ready_state = "unavailable"
                log.warning(
                    "Join control not found for group %s; ready_state=%s title=%r url=%s",
                    group_id, ready_state, title, page.url,
                )
                return "not_found", await _screenshot(page)

            await target.click(timeout=12000)
            await page.wait_for_timeout(1800)
            body_after, iframe_urls_after = await _page_state(page)
            title_after = await page.title()

            if _is_challenge(body_after, iframe_urls_after, page.url, title_after):
                return "challenge", await _screenshot(page)
            if re.search(r"pending|request sent|awaiting approval", body_after, re.I):
                return "pending", await _screenshot(page)
            if re.search(r"already\s+(a\s+)?member|leave\s+(community|group)", body_after, re.I):
                return "already", await _screenshot(page)

            log.info(
                "Roblox Join click completed for group %s; elapsed_ms=%s; membership will be verified by API",
                group_id, round((time.monotonic() - started) * 1000),
            )
            return "clicked", await _screenshot(page)

        except PlaywrightTimeoutError as exc:
            log.warning("Roblox browser timed out for group %s: %s", group_id, exc)
            return "not_found", await _screenshot(page) if page else None
        except Exception:
            log.exception("Unexpected Roblox browser failure for group %s", group_id)
            return "not_found", await _screenshot(page) if page else None
        finally:
            await browser.close()
