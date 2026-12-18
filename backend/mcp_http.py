"""
Public HTTP deployment of the MCP server (python -m backend.mcp_server --http).

Wraps the streamable-HTTP app with:
  - the same per-IP Redis fixed-window limits as the web API (bucket "mcp"),
    using the right-most X-Forwarded-For entry so the IP can't be spoofed;
  - a shared daily cap on law searches, since each one is a Gemini embedding call;
  - GET /api/health for the hosting health check.
Stateless mode is used so a restart on a free instance doesn't break client sessions.
If Redis is missing or down, limits fail open (same as the web API).
"""
from __future__ import annotations

import logging
import time
from typing import Any, Optional

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from backend import mcp_server
from backend.config import settings
from backend.ratelimit import check_limits, client_ip

logger = logging.getLogger("taxmantri.mcp.http")

REDIS_RETRY_S = 60


class RedisProvider:
    """Connects to Redis lazily; after a failure, waits before trying again."""

    def __init__(self, client: Any = None) -> None:
        self._client = client
        self._next_try = 0.0

    async def get(self) -> Optional[Any]:
        if self._client is not None:
            return self._client
        if time.monotonic() < self._next_try:
            return None
        try:
            from backend.cache import create_redis_pool
            self._client = await create_redis_pool()
        except Exception as exc:
            logger.warning("Redis unavailable, MCP rate limits disabled for now: %s", exc)
            self._next_try = time.monotonic() + REDIS_RETRY_S
        return self._client

    async def search_quota_exceeded(self) -> Optional[str]:
        """Count one law search against the shared daily cap."""
        if not settings.rate_limit_enabled:
            return None
        redis = await self.get()
        if redis is None:
            return None
        key = f"rl:global:mcp_search:{int(time.time()) // 86400}"
        try:
            count = await redis.incr(key)
            if count == 1:
                await redis.expire(key, 86400)
        except Exception as exc:
            logger.warning("Search quota check failed (%s); allowing search", exc)
            return None
        if count > settings.mcp_search_daily_cap:
            return "TaxMantri's daily law-search quota is used up. Please try again tomorrow."
        return None


class RateLimitMiddleware:
    """Pure ASGI middleware (keeps streaming responses intact). Counts every POST."""

    def __init__(self, app: ASGIApp, provider: RedisProvider) -> None:
        self.app = app
        self.provider = provider

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] == "POST" and settings.rate_limit_enabled:
            redis = await self.provider.get()
            if redis is not None:
                detail = None
                try:
                    detail = await check_limits(
                        redis, client_ip(Request(scope)), "mcp", settings.mcp_per_minute, settings.mcp_per_day
                    )
                except Exception as exc:
                    logger.warning("Rate limiter unavailable (%s); allowing request", exc)
                if detail:
                    response = JSONResponse({"error": detail}, status_code=429, headers={"Retry-After": "60"})
                    await response(scope, receive, send)
                    return
        await self.app(scope, receive, send)


async def _health(_: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "service": "taxmantri-mcp"})


def create_http_app(redis: Any = None) -> Starlette:
    provider = RedisProvider(redis)
    mcp_server.set_search_guard(provider.search_quota_exceeded)

    # host="0.0.0.0" leaves the localhost-only Host check off, so the public hostname is accepted.
    app = mcp_server.mcp.streamable_http_app(stateless_http=True, host="0.0.0.0")
    app.router.routes.append(Route("/api/health", _health, methods=["GET"]))
    app.add_middleware(RateLimitMiddleware, provider=provider)
    return app
