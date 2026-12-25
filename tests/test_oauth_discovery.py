"""OAuth facade: protected-resource discovery (RFC 9728), same-origin AS metadata,
the /oauth2/* proxy, and the 401 challenge on /mcp.

Exercised at the HTTP layer: the FastMCP Starlette app is driven through httpx's
ASGI transport (lifespan driven manually so the session manager starts). The
facade's calls to the upstream IdP go through httpx and are mocked with respx.
Config is read at request time, so tests monkeypatch `config` freely.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from starlette.middleware import Middleware

import booklore_mcp.app as app_mod
from booklore_mcp import config
from booklore_mcp.app import OAuthChallengeMiddleware, mcp

IDP = "https://kanidm.tailb89add.ts.net"
CLIENT = "openclaw"
USERINFO = f"{IDP}/oauth2/openid/{CLIENT}/userinfo"
AS = f"{IDP}/oauth2/openid/{CLIENT}"

UPSTREAM_CONFIG = {
    "issuer": AS,
    "authorization_endpoint": f"{AS}/authorize",
    "token_endpoint": f"{AS}/token",
    "registration_endpoint": f"{AS}/register",
    "jwks_uri": f"{AS}/jwks",
    "userinfo_endpoint": f"{AS}/userinfo",
    "response_types_supported": ["code"],
    "grant_types_supported": ["authorization_code", "refresh_token"],
}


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
    monkeypatch.setattr(config, "OAUTH_METADATA_TTL", 300.0)
    # Fresh facade client + upstream-metadata cache per test.
    monkeypatch.setattr(app_mod, "_oauth_http", None)
    monkeypatch.setattr(app_mod, "_upstream_cfg", None)
    monkeypatch.setattr(app_mod, "_upstream_cfg_at", 0.0)
    return mcp.http_app(path="/mcp", middleware=[Middleware(OAuthChallengeMiddleware)])


async def request(app, method: str, path: str, **kwargs: Any) -> httpx.Response:
    """One HTTP request against the app, with its lifespan running."""
    async with running_lifespan(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://mcp.test") as http:
            resp = await http.request(method, path, **kwargs)
            await resp.aread()
            return resp


# --- protected-resource metadata (RFC 9728) ---------------------------------


async def test_protected_resource_advertises_own_origin(oidc_http):
    resp = await request(oidc_http, "GET", "/.well-known/oauth-protected-resource")
    assert resp.status_code == 200
    body = resp.json()
    # Facade mode: authorization_servers points at THIS server, not the IdP.
    assert body["authorization_servers"] == ["http://mcp.test"]
    assert body["resource"] == "http://mcp.test/mcp"


async def test_protected_resource_metadata_also_served_path_aware(oidc_http):
    # RFC 9728: well-known segment inserted before the resource path (/mcp).
    resp = await request(oidc_http, "GET", "/.well-known/oauth-protected-resource/mcp")
    assert resp.status_code == 200
    body = resp.json()
    assert body["authorization_servers"] == ["http://mcp.test"]
    assert body["resource"] == "http://mcp.test/mcp"


async def test_protected_resource_metadata_404_in_service_mode(oidc_http, monkeypatch):
    monkeypatch.setattr(config, "AUTH_MODE", "service")
    resp = await request(oidc_http, "GET", "/.well-known/oauth-protected-resource")
    assert resp.status_code == 404


# --- same-origin AS metadata -------------------------------------------------


async def test_as_metadata_rewritten_to_own_origin(oidc_http, respx_mock):
    discovery = respx_mock.get(f"{AS}/.well-known/openid-configuration").mock(
        return_value=httpx.Response(200, json=UPSTREAM_CONFIG)
    )
    for path in (
        "/.well-known/oauth-authorization-server",
        "/.well-known/openid-configuration",
        "/.well-known/oauth-authorization-server/mcp",
        "/.well-known/openid-configuration/mcp",
    ):
        resp = await request(oidc_http, "GET", path)
        assert resp.status_code == 200, path
        body = resp.json()
        assert body["issuer"] == "http://mcp.test"  # self: SDK validates issuer == origin
        assert body["token_endpoint"] == "http://mcp.test/oauth2/token"
        assert body["registration_endpoint"] == "http://mcp.test/oauth2/register"
        assert body["jwks_uri"] == "http://mcp.test/oauth2/jwks"
        assert body["userinfo_endpoint"] == "http://mcp.test/oauth2/userinfo"
        # The authorization hop stays on the IdP — it's done by the user's browser.
        assert body["authorization_endpoint"] == f"{AS}/authorize"
        assert body["response_types_supported"] == ["code"]
    assert discovery.call_count == 1  # upstream doc fetched once, then cached


async def test_as_metadata_404_in_service_mode(oidc_http, monkeypatch):
    monkeypatch.setattr(config, "AUTH_MODE", "service")
    resp = await request(oidc_http, "GET", "/.well-known/openid-configuration")
    assert resp.status_code == 404


async def test_as_metadata_502_when_upstream_unreachable(oidc_http, respx_mock):
    respx_mock.get(f"{AS}/.well-known/openid-configuration").mock(
        side_effect=httpx.ConnectError("no route")
    )
    resp = await request(oidc_http, "GET", "/.well-known/oauth-authorization-server")
    assert resp.status_code == 502


# --- /oauth2/* proxy ----------------------------------------------------------


async def test_oauth2_token_is_proxied_to_upstream(oidc_http, respx_mock):
    token_route = respx_mock.post(f"{AS}/token").mock(
        return_value=httpx.Response(200, json={"access_token": "at-123", "token_type": "Bearer"})
    )
    resp = await request(
        oidc_http,
        "POST",
        "/oauth2/token",
        content=b"grant_type=authorization_code&code=abc&redirect_uri=http://mcp.test/cb",
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    assert resp.status_code == 200
    assert resp.json()["access_token"] == "at-123"
    sent = token_route.calls.last.request
    assert sent.url == f"{AS}/token"
    assert b"grant_type=authorization_code" in sent.content


async def test_oauth2_register_and_jwks_are_proxied(oidc_http, respx_mock):
    reg = respx_mock.post(f"{AS}/register").mock(
        return_value=httpx.Response(201, json={"client_id": "dyn-1"})
    )
    resp = await request(
        oidc_http, "POST", "/oauth2/register", json={"redirect_uris": ["http://mcp.test/cb"]}
    )
    assert resp.status_code == 201
    assert resp.json()["client_id"] == "dyn-1"
    assert reg.calls.last.request.url == f"{AS}/register"

    jwks = respx_mock.get(f"{AS}/jwks").mock(return_value=httpx.Response(200, json={"keys": []}))
    resp = await request(oidc_http, "GET", "/oauth2/jwks")
    assert resp.status_code == 200
    assert jwks.called


async def test_oauth2_proxy_404_in_service_mode_and_path_traversal_blocked(oidc_http, monkeypatch):
    monkeypatch.setattr(config, "AUTH_MODE", "service")
    resp = await request(oidc_http, "POST", "/oauth2/token", content=b"x=1")
    assert resp.status_code == 404
    monkeypatch.setattr(config, "AUTH_MODE", "oidc")
    resp = await request(oidc_http, "GET", "/oauth2/..%2Fsecret")
    assert resp.status_code in (404, 400)


# --- 401 challenge on /mcp ----------------------------------------------------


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
