"""Persistent cache for public, reusable Roblox static assets.

Only successful, explicitly public static responses are cached. Authenticated
HTML, JSON/API responses, cookies, and private/no-store responses are never
stored or replayed.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from urllib.parse import urlparse

import aiohttp

log = logging.getLogger(__name__)

STATIC_TYPES = {"script", "stylesheet", "font", "image"}
ALLOWED_HOST_SUFFIXES = ("roblox.com", "rbxcdn.com")
MAX_OBJECT_BYTES = 20 * 1024 * 1024
CACHE_CONTROL = "public, max-age=86400"


def _enabled() -> bool:
    required = (
        "R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY",
        "R2_BUCKET", "CF_API_TOKEN", "CF_ACCOUNT_ID", "CF_D1_DATABASE_ID",
    )
    return all(os.getenv(name) for name in required)


class RobloxAssetCache:
    def __init__(self) -> None:
        self.enabled = _enabled()
        self.bucket = os.getenv("R2_BUCKET", "deadair-roblox-assets")
        self._s3 = None
        self._session: aiohttp.ClientSession | None = None
        self.hits = 0
        self.misses = 0
        if self.enabled:
            try:
                import boto3
                from botocore.config import Config
                endpoint = f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com"
                self._s3 = boto3.client(
                    "s3", endpoint_url=endpoint,
                    aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
                    aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
                    region_name="auto", config=Config(signature_version="s3v4"),
                )
            except Exception:
                log.exception("Could not initialize Roblox R2 asset cache")
                self.enabled = False

    async def start(self) -> None:
        if not self.enabled:
            log.info("Roblox persistent asset cache disabled (Cloudflare credentials not configured)")
            return
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12))
        await self._d1(
            "CREATE TABLE IF NOT EXISTS asset_cache ("
            "url_hash TEXT PRIMARY KEY, host TEXT NOT NULL, content_type TEXT NOT NULL, "
            "etag TEXT, last_modified TEXT, bytes INTEGER NOT NULL, "
            "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "last_accessed TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        log.info("Roblox persistent asset cache ready: R2 bucket=%s", self.bucket)

    async def close(self) -> None:
        if self._session:
            await self._session.close()
            self._session = None

    @staticmethod
    def _eligible(url: str, resource_type: str) -> bool:
        if resource_type not in STATIC_TYPES:
            return False
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        return parsed.scheme == "https" and any(
            host == suffix or host.endswith("." + suffix)
            for suffix in ALLOWED_HOST_SUFFIXES
        )

    @staticmethod
    def _key(url: str) -> str:
        return "roblox-static/" + hashlib.sha256(url.encode("utf-8")).hexdigest()

    async def _d1(self, sql: str, params: list | None = None) -> None:
        if not self.enabled or not self._session:
            return
        url = (
            "https://api.cloudflare.com/client/v4/accounts/"
            f"{os.environ['CF_ACCOUNT_ID']}/d1/database/"
            f"{os.environ['CF_D1_DATABASE_ID']}/query"
        )
        headers = {"Authorization": f"Bearer {os.environ['CF_API_TOKEN']}"}
        try:
            async with self._session.post(
                url, headers=headers,
                json={"sql": sql, "params": params or []},
            ) as response:
                if response.status >= 400:
                    log.warning("Roblox cache D1 metadata write failed: HTTP %s", response.status)
                    return
                payload = await response.json()
                if not payload.get("success"):
                    log.warning("Roblox cache D1 metadata query unsuccessful")
        except Exception:
            log.debug("Roblox cache D1 metadata unavailable", exc_info=True)

    async def _get(self, key: str):
        try:
            return await asyncio.to_thread(self._s3.get_object, Bucket=self.bucket, Key=key)
        except Exception as exc:
            response = getattr(exc, "response", {})
            if response.get("Error", {}).get("Code") in ("NoSuchKey", "404", "NotFound"):
                return None
            log.debug("R2 asset cache read failed", exc_info=True)
            return None

    async def handle(self, route) -> None:
        request = route.request
        if not self.enabled or not self._eligible(request.url, request.resource_type):
            await route.continue_()
            return

        key = self._key(request.url)
        cached = await self._get(key)
        if cached:
            try:
                body = await asyncio.to_thread(cached["Body"].read)
                if body:
                    self.hits += 1
                    await self._d1(
                        "UPDATE asset_cache SET last_accessed=CURRENT_TIMESTAMP WHERE url_hash=?",
                        [key.rsplit("/", 1)[-1]],
                    )
                    await route.fulfill(
                        status=200, body=body,
                        content_type=cached.get("ContentType", "application/octet-stream"),
                        headers={"cache-control": CACHE_CONTROL, "x-deadair-cache": "HIT"},
                    )
                    return
            except Exception:
                log.debug("Could not serve cached Roblox asset", exc_info=True)

        self.misses += 1
        try:
            response = await route.fetch(timeout=30000)
            headers = {k.lower(): v for k, v in response.headers.items()}
            content_type = headers.get("content-type", "").split(";", 1)[0].lower()
            cache_control = headers.get("cache-control", "").lower()
            body = await response.body()
            public = "public" in cache_control and not any(
                flag in cache_control for flag in ("private", "no-store", "no-cache")
            )
            safe_type = (
                content_type.startswith(("text/css", "application/javascript", "text/javascript",
                                         "image/", "font/", "application/font"))
                and not content_type.startswith(("text/html", "application/json"))
            )
            if (response.status == 200 and public and safe_type and not headers.get("set-cookie")
                    and 0 < len(body) <= MAX_OBJECT_BYTES):
                await asyncio.to_thread(
                    self._s3.put_object, Bucket=self.bucket, Key=key, Body=body,
                    ContentType=content_type, CacheControl=CACHE_CONTROL,
                )
                await self._d1(
                    "INSERT INTO asset_cache (url_hash,host,content_type,etag,last_modified,bytes) "
                    "VALUES (?,?,?,?,?,?) ON CONFLICT(url_hash) DO UPDATE SET "
                    "content_type=excluded.content_type,etag=excluded.etag,"
                    "last_modified=excluded.last_modified,bytes=excluded.bytes,"
                    "last_accessed=CURRENT_TIMESTAMP",
                    [key.rsplit("/", 1)[-1], urlparse(request.url).hostname or "",
                     content_type, headers.get("etag"), headers.get("last-modified"), str(len(body))],
                )
            await route.fulfill(response=response)
        except Exception:
            log.debug("Roblox asset cache miss fallback failed; continuing origin request", exc_info=True)
            try:
                await route.continue_()
            except Exception:
                pass

    def stats(self) -> dict:
        return {"enabled": self.enabled, "hits": self.hits, "misses": self.misses}
