"""Browser fallback for Roblox group joins with page-load diagnostics.

The normal Roblox Join control is used only when it is present. CAPTCHA and
security challenges are never solved or bypassed.
"""
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path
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


async def _click_join_button_recorded(cookie: str, group_id: int, video_dir: str) -> tuple[str, bytes | None]:
    """Run the normal visible-page flow and record this single browser session."""
    if not cookie:
        return "login_required", None

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu",
                "--disable-background-networking", "--disable-extensions",
                "--disable-sync", "--disable-translate",
                "--renderer-process-limit=2", "--js-flags=--max-old-space-size=192",
            ],
        )
        context = None
        try:
            context = await browser.new_context(
                viewport={"width": 1024, "height": 700},
                record_video_dir=video_dir,
                record_video_size={"width": 640, "height": 438},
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
            # Keep HTML/CSS/JS so the Join UI hydrates, but skip heavy media payloads.
            async def trim_heavy_resources(route):
                if route.request.resource_type in {"image", "font", "media"}:
                    await route.abort()
                else:
                    await route.continue_()

            await context.route("**/*", trim_heavy_resources)
            page = await context.new_page()

            request_started = {}

            def on_request(request):
                request_started[id(request)] = __import__("time").monotonic()
                log.info(
                    "BROWSER NET -> %s %s type=%s",
                    request.method, _safe_url(request.url), request.resource_type,
                )

            def on_response(response):
                request = response.request
                started = request_started.pop(id(request), None)
                elapsed_ms = round((__import__("time").monotonic() - started) * 1000) if started else None
                log.info(
                    "BROWSER NET <- %s %s status=%s type=%s duration_ms=%s",
                    request.method, _safe_url(response.url), response.status,
                    request.resource_type, elapsed_ms,
                )
                # Log only non-sensitive diagnostic headers. Never log cookies,
                # authorization headers, challenge tokens, or response bodies.
                try:
                    headers = response.headers
                    safe_headers = {
                        key: headers[key]
                        for key in ("content-type", "content-length", "cache-control", "server")
                        if key in headers
                    }
                    if safe_headers:
                        log.info("BROWSER NET headers %s: %s", _safe_url(response.url), safe_headers)
                except Exception:
                    log.debug("Could not read response headers for %s", _safe_url(response.url))

            def on_request_failed(request):
                started = request_started.pop(id(request), None)
                elapsed_ms = round((__import__("time").monotonic() - started) * 1000) if started else None
                log.warning(
                    "BROWSER NET xx %s %s type=%s duration_ms=%s failure=%s",
                    request.method, _safe_url(request.url), request.resource_type,
                    elapsed_ms, request.failure or "unknown",
                )

            def on_console(message):
                log.info("BROWSER CONSOLE %s: %s", message.type.upper(), message.text[:1000])

            def on_page_error(error):
                log.error("BROWSER JS EXCEPTION: %s", str(error)[:1500])

            def on_page_crash():
                log.error("BROWSER PAGE CRASHED")

            def on_frame_navigated(frame):
                log.info(
                    "BROWSER FRAME NAVIGATED main=%s url=%s",
                    frame == page.main_frame, _safe_url(frame.url),
                )

            page.on("request", on_request)
            page.on("response", on_response)
            page.on("requestfailed", on_request_failed)
            page.on("console", on_console)
            page.on("pageerror", on_page_error)
            page.on("crash", on_page_crash)
            page.on("framenavigated", on_frame_navigated)

            url = f"https://www.roblox.com/communities/{int(group_id)}"
            log.info("Roblox browser opening community page for group %s", group_id)

            # "commit" returns as soon as the main document response is committed.
            # Roblox can continue loading/hydrating without blocking this function.
            navigation_started = __import__("time").monotonic()
            response = None
            try:
                response = await page.goto(url, wait_until="commit", timeout=45000)
            except PlaywrightTimeoutError:
                log.exception("Roblox main document did not commit within 45s for group %s", group_id)
            log.info(
                "Roblox navigation group %s: status=%s final_url=%s elapsed_ms=%s",
                group_id, response.status if response else "none", _safe_url(page.url),
                round((__import__("time").monotonic() - navigation_started) * 1000),
            )

            join_button = page.get_by_role(
                "button", name=re.compile(r"^\s*join(?:\s+(?:community|group))?\s*$", re.I)
            )

            # Wait up to 60s for the actual community UI. A timeout is diagnostic,
            # not fatal: capture the partially rendered page and its timings anyway.
            try:
                await page.wait_for_function(
                    """() => {
                        const text = (document.body?.innerText || '').toLowerCase();
                        const hasJoin = [...document.querySelectorAll('button,[role="button"]')]
                            .some(el => /^\s*join(?:\s+(?:community|group))?\s*$/i.test(el.innerText || el.getAttribute('aria-label') || ''));
                        const hasMember = /already\s+(a\s+)?member|leave\s+(community|group)/i.test(text);
                        const hasChallenge = /captcha|verify you are human|security check|complete the challenge|unusual activity/i.test(text);
                        return hasJoin || hasMember || hasChallenge;
                    }""",
                    timeout=35000,
                )
                log.info("Roblox community UI reached a recognizable state for group %s", group_id)
            except PlaywrightTimeoutError:
                log.warning("Roblox community UI still not ready after 35s for group %s", group_id)

            # Give any final paint a moment, but never wait indefinitely for load/networkidle.
            await page.wait_for_timeout(1000)

            try:
                body, iframe_urls, page_url, title = await _page_state(page)
            except Exception:
                log.exception("Could not read complete page state for group %s", group_id)
                body, iframe_urls, page_url, title = "", [], page.url, ""
            try:
                join_count = await join_button.count()
            except Exception:
                join_count = -1
            log.info(
                "Roblox page state group %s: title=%r url=%s body_chars=%s iframe_count=%s join_buttons=%s",
                group_id, title[:120], _safe_url(page_url), len(body), len(iframe_urls), join_count,
            )

            # DevTools-style timing: DNS, TCP, TLS, TTFB, DOM milestones and
            # resource request durations. These are HTTP/browser latency metrics,
            # not ICMP ping; ICMP is commonly unavailable in hosted containers.
            try:
                diagnostics = await page.evaluate("""() => {
                    const nav = performance.getEntriesByType('navigation')[0];
                    const round = n => Number.isFinite(n) ? Math.round(n) : null;
                    return {
                        readyState: document.readyState,
                        visibilityState: document.visibilityState,
                        htmlLength: document.documentElement?.outerHTML?.length || 0,
                        bodyTextLength: document.body?.innerText?.length || 0,
                        scripts: document.scripts.length,
                        stylesheets: document.styleSheets.length,
                        navigationTiming: nav ? {
                            dnsMs: round(nav.domainLookupEnd - nav.domainLookupStart),
                            tcpMs: round(nav.connectEnd - nav.connectStart),
                            tlsMs: nav.secureConnectionStart ? round(nav.connectEnd - nav.secureConnectionStart) : null,
                            requestToFirstByteMs: round(nav.responseStart - nav.requestStart),
                            responseDownloadMs: round(nav.responseEnd - nav.responseStart),
                            domInteractiveMs: round(nav.domInteractive),
                            domContentLoadedMs: round(nav.domContentLoadedEventEnd),
                            loadEventMs: round(nav.loadEventEnd),
                            transferSize: nav.transferSize,
                            protocol: nav.nextHopProtocol
                        } : null,
                        resources: performance.getEntriesByType('resource').map(entry => ({
                            name: entry.name,
                            initiatorType: entry.initiatorType,
                            durationMs: Math.round(entry.duration),
                            dnsMs: Math.round(entry.domainLookupEnd - entry.domainLookupStart),
                            connectMs: Math.round(entry.connectEnd - entry.connectStart),
                            ttfbMs: Math.round(entry.responseStart - entry.requestStart),
                            transferSize: entry.transferSize,
                            encodedBodySize: entry.encodedBodySize
                        }))
                    };
                }""")
                resources = diagnostics.pop("resources", [])
                log.info("BROWSER DOCUMENT group %s: %s", group_id, diagnostics)
                for resource in resources:
                    log.info(
                        "BROWSER RESOURCE group %s: %s initiator=%s duration_ms=%s dns_ms=%s connect_ms=%s ttfb_ms=%s transfer=%s encoded=%s",
                        group_id, _safe_url(resource.get("name", "")),
                        resource.get("initiatorType"), resource.get("durationMs"),
                        resource.get("dnsMs"), resource.get("connectMs"), resource.get("ttfbMs"),
                        resource.get("transferSize"), resource.get("encodedBodySize"),
                    )
            except Exception:
                log.exception("Could not collect browser performance diagnostics for group %s", group_id)

            if _is_challenge(body, iframe_urls, page_url, title):
                return "challenge", await _screenshot(page)

            if "log in" in body.lower() and "sign up" in body.lower():
                return "login_required", await _screenshot(page)

            if re.search(r"already\s+(a\s+)?member|leave\s+(community|group)", body, re.I):
                return "already", None

            # Log the rendered controls so the actual Join element can be identified.
            controls = await page.locator("button, [role='button'], a").evaluate_all("""els => els.map(el => {
                const r = el.getBoundingClientRect(), s = getComputedStyle(el);
                return {tag: el.tagName, text: (el.innerText || el.getAttribute('aria-label') || '').trim().slice(0, 100),
                    visible: !!(r.width && r.height) && s.visibility !== 'hidden' && s.display !== 'none',
                    disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true',
                    x: r.x, y: r.y, width: r.width, height: r.height,
                    background: s.backgroundColor, color: s.color, className: String(el.className || '').slice(0, 120)};
            })""")
            for control in controls:
                log.info("ROBLOX CONTROL group %s: %s", group_id, control)

            join_locator = page.locator("button, [role='button'], a").filter(
                has_text=re.compile(r"^\s*join(?:\s+(?:community|group))?\s*$", re.I)
            )
            target = None
            for index in range(await join_locator.count()):
                item = join_locator.nth(index)
                if await item.is_visible() and await item.is_enabled():
                    target = item
                    break
            if target is None:
                log.warning("No visible enabled Join control found for group %s", group_id)
                return "not_found", await _screenshot(page)

            box = await target.bounding_box()
            if not box:
                return "not_found", await _screenshot(page)
            x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
            log.info("ROBLOX JOIN POINTER group %s: moving to x=%.1f y=%.1f", group_id, x, y)
            await page.mouse.move(x, y, steps=24)
            await page.wait_for_timeout(350)
            await page.mouse.click(x, y)
            log.info("ROBLOX JOIN POINTER group %s: physical click dispatched", group_id)

            # Repeatedly inspect the rendered page while Roblox/React processes the click.
            last_body = ""
            for second in range(15):
                await page.wait_for_timeout(1000)
                try:
                    body, iframe_urls, page_url, title = await _page_state(page)
                except Exception:
                    log.exception("Could not inspect Roblox page after click for group %s", group_id)
                    continue

                last_body = body
                log.info(
                    "ROBLOX PAGE MONITOR group %s: second=%s title=%r url=%s body_chars=%s",
                    group_id, second + 1, title[:100], _safe_url(page_url), len(body),
                )
                if _is_challenge(body, iframe_urls, page_url, title):
                    return "challenge", await _screenshot(page)
                if re.search(r"pending|request sent|awaiting approval", body, re.I):
                    return "pending", None
                if re.search(r"already\s+(a\s+)?member|leave\s+(community|group)", body, re.I):
                    return "already", None

                try:
                    visible_join = await page.locator("button, [role='button'], a").filter(
                        has_text=re.compile(r"^\s*join(?:\s+(?:community|group))?\s*$", re.I)
                    ).count()
                except Exception:
                    visible_join = -1
                log.info("ROBLOX PAGE MONITOR group %s: join_control_count=%s", group_id, visible_join)

            log.warning(
                "Join click dispatched but page state stayed ambiguous after 15s for group %s; body_tail=%r",
                group_id, last_body[-500:],
            )
            return "clicked", await _screenshot(page)
        except PlaywrightTimeoutError:
            log.exception("Roblox browser timed out while loading group %s", group_id)
            try:
                return "challenge", await _screenshot(page)
            except Exception:
                return "challenge", None
        finally:
            if context is not None:
                try:
                    await context.close()  # finalizes the WebM before it is read
                except Exception:
                    log.exception("Could not close the recorded Roblox browser context")
            await browser.close()


async def click_join_button(cookie: str, group_id: int) -> tuple[str, bytes | None, str | None]:
    """Return (status, screenshot, temporary WebM path) without loading video into RAM."""
    if not cookie:
        return "login_required", None, None

    final_video = "/tmp/deadair-latest-browser.webm"
    with tempfile.TemporaryDirectory(prefix="deadair-browser-") as video_dir:
        status, screenshot = await _click_join_button_recorded(cookie, group_id, video_dir)
        recordings = list(Path(video_dir).glob("*.webm"))
        if not recordings:
            log.warning("No Roblox browser recording was produced for group %s", group_id)
            return status, screenshot, None
        try:
            staging = final_video + ".new"
            shutil.copyfile(recordings[0], staging)
            os.replace(staging, final_video)
            log.info("Roblox browser recording saved for group %s: %s bytes",
                     group_id, Path(final_video).stat().st_size)
            return status, screenshot, final_video
        except OSError:
            log.exception("Could not save Roblox browser recording for group %s", group_id)
            return status, screenshot, None
