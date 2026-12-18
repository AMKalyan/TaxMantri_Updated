"""
Tests for the public HTTP deployment of the MCP server: health check, per-IP
rate limiting (same rules as the web API) and the daily search cap.
"""
import asyncio

import pytest
from starlette.testclient import TestClient

from backend import mcp_server
from backend.config import settings
from backend.mcp_http import RedisProvider, create_http_app


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, int] = {}

    async def incr(self, key: str) -> int:
        self.data[key] = self.data.get(key, 0) + 1
        return self.data[key]

    async def expire(self, key: str, ttl: int) -> bool:
        return True


INIT = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
}
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture(autouse=True)
def _reset_guard():
    yield
    mcp_server.set_search_guard(None)


@pytest.fixture
def limits(monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "trusted_proxy_hops", 1)
    monkeypatch.setattr(settings, "mcp_per_minute", 2)


def _post(client, xff):
    return client.post("/mcp", json=INIT, headers={**HEADERS, "X-Forwarded-For": xff})


def test_health_endpoint():
    with TestClient(create_http_app(redis=FakeRedis())) as client:
        r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_initialize_works_over_http(limits):
    with TestClient(create_http_app(redis=FakeRedis())) as client:
        r = _post(client, "203.0.113.7")
    assert r.status_code == 200


def test_per_ip_limit_returns_429(limits):
    with TestClient(create_http_app(redis=FakeRedis())) as client:
        codes = [_post(client, "203.0.113.7").status_code for _ in range(3)]
        other_ip = _post(client, "198.51.100.4").status_code
    assert codes[0] == 200 and codes[1] == 200 and codes[2] == 429
    assert other_ip == 200


def test_forged_leftmost_ip_does_not_bypass_limit(limits):
    with TestClient(create_http_app(redis=FakeRedis())) as client:
        codes = [_post(client, f"9.9.9.{i}, 203.0.113.7").status_code for i in range(3)]
    assert codes[2] == 429


def test_daily_search_cap(monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "mcp_search_daily_cap", 1)
    provider = RedisProvider(FakeRedis())

    async def run():
        return await provider.search_quota_exceeded(), await provider.search_quota_exceeded()

    first, second = asyncio.run(run())
    assert first is None
    assert "quota" in second


def test_search_tool_reports_exhausted_quota():
    from mcp import Client

    async def guard():
        return "TaxMantri's daily law-search quota is used up. Please try again tomorrow."

    mcp_server.set_search_guard(guard)

    async def run():
        async with Client(mcp_server.mcp) as client:
            return await client.call_tool("search_tax_law", {"query": "80C"})

    result = asyncio.run(run())
    assert result.is_error
    assert "quota" in result.content[0].text
