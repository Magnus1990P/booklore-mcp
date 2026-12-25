"""OAuth protected-resource discovery (RFC 9728) and the 401 challenge on /mcp.

Exercised at the HTTP layer: the FastMCP Starlette app is driven through httpx's
ASGI transport (with its lifespan driven manually, so the session manager starts).
These routes never call BookLore, so no respx mocking is needed. Config is read at
request time, so tests monkeypatch `config` freely.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from starlette.middleware import Middleware

from booklore_mcp import config
from booklore_mcp.app import OAuthChallengeMiddleware, mcp

IDP = "https://kanidm.tailb89add.ts.net"
CLIENT = "openclaw"
USERINFO = f"{IDP}/oauth2/openid/{CLIENT}/userinfo"
AS = f"{IDP}/oauth2/openid/{CLIENT}"


@asynccontextmanager
async def running_lifespan(app: Any) -> AsyncIterator[None]:
    """Drive a Starlette app's ASGI lifespan (startup ... shutdown) around a block."""
    started = asyncio.Event()
    shutdown_requested = asyncio.Event()
    done = asyncio.Event()

    async def receive() -> dict:
        if not started.is_set():
            return {"type": "lifespan.startup"}
        await shutdown_requested.wait()
        return {"type": "lifespan.shutdown"}

    async def send(message: dict) -> None:
        if message["type"] == "lifespan.startup.complete":
            started.set()
        if message["type"] == "lifespan.shutdown.complete":
            done.set()

    task = asyncio.create_task(app({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send))
    await started.wait()
    try:
        yield
    finally:
        shutdown_requested.set()
        await done.wait()
        await task


@pytest.fixture
def oidc_http(monkeypatch):
    monkeypatch.setattr(config, "AUTH_MODE", "oidc")
    monkeypatch.setattr(config, "OIDC_USERINFO_URL", USERINFO)
    monkeypatch.setattr(config, "OAUTH_AUTHORIZATION_SERVER", None)
    monkeypatch.setattr(config, "ALLOW_SERVICE_FALLBACK", False)
    monkeypatch.setattr(config, "TRUST_PROXY_HEADERS", False)
    monkeypatch.setattr(config, "MCP_PATH", "/mcp")
    return mcp.http_app(path="/mcp", middleware=[Middleware(OAuthChallengeMiddleware)])


async def request(app, method: str, path: str, **kwargs: Any) -> httpx.Response:
    """One HTTP request against the app, with its lifespan running."""
    async with running_lifespan(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://mcp.test") as http:
            resp = await http.request(method, path, **kwargs)
            await resp.aread()
            return resp


async def test_protected_resource_metadata_derived_from_userinfo_url(oidc_http):
    resp = await request(oidc_http, "GET", "/.well-known/oauth-protected-resource")
    assert resp.status_code == 200
    body = resp.json()
    assert body["authorization_servers"] == [AS]  # userinfo URL minus /userinfo
    assert body["resource"] == "http://mcp.test/mcp"


async def test_protected_resource_metadata_uses_explicit_authorization_server(
    oidc_http, monkeypatch
):
    other = f"{IDP}/oauth2/openid/grimmory"
    monkeypatch.setattr(config, "OAUTH_AUTHORIZATION_SERVER", other)
    resp = await request(oidc_http, "GET", "/.well-known/oauth-protected-resource")
    assert resp.json()["authorization_servers"] == [other]


async def test_protected_resource_metadata_also_served_path_aware(oidc_http):
    # RFC 9728: well-known segment inserted before the resource path (/mcp).
    resp = await request(oidc_http, "GET", "/.well-known/oauth-protected-resource/mcp")
    assert resp.status_code == 200
    body = resp.json()
    assert body["authorization_servers"] == [AS]
    assert body["resource"] == "http://mcp.test/mcp"


async def test_protected_resource_metadata_404_in_service_mode(oidc_http, monkeypatch):
    monkeypatch.setattr(config, "AUTH_MODE", "service")
    resp = await request(oidc_http, "GET", "/.well-known/oauth-protected-resource")
    assert resp.status_code == 404


async def test_mcp_endpoint_challenges_tokenless_requests_when_fallback_off(oidc_http):
    resp = await request(
        oidc_http,
        "POST",
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        headers={"Accept": "application/json, text/event-stream"},
    )
    assert resp.status_code == 401
    challenge = resp.headers["www-authenticate"]
    assert challenge.startswith("Bearer ")
    assert (
        'resource_metadata="http://mcp.test/.well-known/oauth-protected-resource/mcp"' in challenge
    )


async def test_mcp_endpoint_passes_through_when_fallback_on(oidc_http, monkeypatch):
    monkeypatch.setattr(config, "ALLOW_SERVICE_FALLBACK", True)
    resp = await request(
        oidc_http,
        "POST",
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        headers={"Accept": "application/json, text/event-stream"},
    )
    assert resp.status_code != 401
    assert "www-authenticate" not in resp.headers


async def test_mcp_endpoint_passes_through_with_bearer_token(oidc_http):
    resp = await request(
        oidc_http,
        "POST",
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer some-oidc-token",
        },
    )
    assert resp.status_code != 401
    assert "www-authenticate" not in resp.headers
