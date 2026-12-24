"""Per-user OIDC session resolution (BOOKLORE_AUTH_MODE=oidc).

The in-memory FastMCP client has no real HTTP request, so tests monkeypatch
`sessions.get_http_request` to return a fake request carrying the headers an
OpenClaw MCP client (or a trusted oauth proxy) would send. respx intercepts
both the IdP userinfo call and the BookLore API calls.
"""

from __future__ import annotations

import httpx
import pytest
from fastmcp import Client

import booklore_mcp.sessions as sessions_mod
from booklore_mcp import config, runtime
from booklore_mcp.app import mcp
from booklore_mcp.client import BookLoreClient
from booklore_mcp.sessions import SessionRegistry

BASE = "http://booklore.test"
IDP = "https://idp.test/oauth2/openid/booklore/userinfo"


class _FakeRequest:
    def __init__(self, headers: dict[str, str]):
        self.headers = headers


def _no_request() -> None:
    raise RuntimeError("No active HTTP request found.")


def _bearer(monkeypatch, token: str | None, extra: dict[str, str] | None = None) -> None:
    headers = dict(extra or {})
    if token is not None:
        headers["authorization"] = f"Bearer {token}"
    monkeypatch.setattr(sessions_mod, "get_http_request", lambda: _FakeRequest(headers))


@pytest.fixture
def oidc(respx_mock, monkeypatch):
    """A SessionRegistry wired into runtime.client, with oidc-mode config."""
    monkeypatch.setattr(config, "AUTH_MODE", "oidc")
    monkeypatch.setattr(config, "OIDC_USERINFO_URL", IDP)
    monkeypatch.setattr(config, "OIDC_USERNAME_CLAIM", "preferred_username")
    monkeypatch.setattr(config, "ALLOWED_USERS", frozenset())
    monkeypatch.setattr(config, "ALLOW_SERVICE_FALLBACK", True)
    monkeypatch.setattr(config, "TRUST_PROXY_HEADERS", False)
    monkeypatch.setattr(config, "SESSION_TTL", 3600.0)
    monkeypatch.setattr(config, "MAX_SESSIONS", 64)
    registry = SessionRegistry()
    login = respx_mock.post(f"{BASE}/api/v1/auth/login").mock(
        return_value=httpx.Response(200, json={"accessToken": "svc-acc", "refreshToken": "svc-ref"})
    )
    client = BookLoreClient(BASE, "tester", "secret")
    client._resolver = registry.resolve
    old_client, old_sessions = runtime.client, runtime.sessions
    runtime.client, runtime.sessions = client, registry
    yield respx_mock, registry, login
    runtime.client, runtime.sessions = old_client, old_sessions


async def test_forwarded_token_runs_as_that_user(oidc, monkeypatch):
    respx_mock, _registry, login = oidc
    userinfo = respx_mock.get(IDP).mock(
        return_value=httpx.Response(200, json={"preferred_username": "alice"})
    )
    books = respx_mock.get(f"{BASE}/api/v1/books").mock(return_value=httpx.Response(200, json=[]))
    _bearer(monkeypatch, "alice-oidc-token")

    async with Client(mcp) as mcp_client:
        await mcp_client.call_tool("list_books", {})

    # Token validated at the IdP, then forwarded verbatim to BookLore; no service login.
    assert userinfo.called
    assert userinfo.calls.last.request.headers["Authorization"] == "Bearer alice-oidc-token"
    assert books.calls.last.request.headers["Authorization"] == "Bearer alice-oidc-token"
    assert not login.called


async def test_session_is_cached_per_token(oidc, monkeypatch):
    respx_mock, _registry, _login = oidc
    userinfo = respx_mock.get(IDP).mock(
        return_value=httpx.Response(200, json={"preferred_username": "alice"})
    )
    respx_mock.get(f"{BASE}/api/v1/books").mock(return_value=httpx.Response(200, json=[]))
    _bearer(monkeypatch, "alice-oidc-token")

    async with Client(mcp) as mcp_client:
        await mcp_client.call_tool("list_books", {})
        await mcp_client.call_tool("list_books", {})

    assert userinfo.call_count == 1  # validated once, then served from the session cache


async def test_invalid_token_is_rejected_never_downgraded_to_service(oidc, monkeypatch):
    respx_mock, _registry, login = oidc
    respx_mock.get(IDP).mock(return_value=httpx.Response(401))
    books = respx_mock.get(f"{BASE}/api/v1/books").mock(return_value=httpx.Response(200, json=[]))
    _bearer(monkeypatch, "stale-token")

    with pytest.raises(Exception, match="rejected the session token"):
        async with Client(mcp) as mcp_client:
            await mcp_client.call_tool("list_books", {})

    assert not books.called
    assert not login.called  # a bad token must not silently become the service account


async def test_no_token_falls_back_to_service_account(oidc, monkeypatch):
    respx_mock, _registry, login = oidc
    books = respx_mock.get(f"{BASE}/api/v1/books").mock(return_value=httpx.Response(200, json=[]))
    _bearer(monkeypatch, None)  # request without a token

    async with Client(mcp) as mcp_client:
        await mcp_client.call_tool("list_books", {})

    assert login.called
    assert books.calls.last.request.headers["Authorization"] == "Bearer svc-acc"


async def test_no_request_at_all_falls_back_to_service_account(oidc, monkeypatch):
    """stdio transport: no HTTP request context -> service account."""
    respx_mock, _registry, login = oidc
    books = respx_mock.get(f"{BASE}/api/v1/books").mock(return_value=httpx.Response(200, json=[]))
    monkeypatch.setattr(sessions_mod, "get_http_request", _no_request)

    async with Client(mcp) as mcp_client:
        await mcp_client.call_tool("list_books", {})

    assert login.called
    assert books.calls.last.request.headers["Authorization"] == "Bearer svc-acc"


async def test_no_token_with_fallback_disabled_raises(oidc, monkeypatch):
    respx_mock, _registry, login = oidc
    monkeypatch.setattr(config, "ALLOW_SERVICE_FALLBACK", False)
    strict = SessionRegistry()
    runtime.client._resolver = strict.resolve
    _bearer(monkeypatch, None)

    with pytest.raises(Exception, match="fallback is disabled"):
        async with Client(mcp) as mcp_client:
            await mcp_client.call_tool("list_books", {})

    assert not login.called


async def test_allowed_users_denies_unlisted_user(oidc, monkeypatch):
    respx_mock, _registry, login = oidc
    monkeypatch.setattr(config, "ALLOWED_USERS", frozenset({"bob"}))
    restricted = SessionRegistry()
    runtime.client._resolver = restricted.resolve
    respx_mock.get(IDP).mock(return_value=httpx.Response(200, json={"preferred_username": "alice"}))
    books = respx_mock.get(f"{BASE}/api/v1/books").mock(return_value=httpx.Response(200, json=[]))
    _bearer(monkeypatch, "alice-oidc-token")

    with pytest.raises(Exception, match="not in BOOKLORE_ALLOWED_USERS"):
        async with Client(mcp) as mcp_client:
            await mcp_client.call_tool("list_books", {})

    assert not books.called
    assert not login.called


async def test_proxy_token_header_used_only_when_trusted(oidc, monkeypatch):
    respx_mock, registry, login = oidc
    userinfo = respx_mock.get(IDP).mock(
        return_value=httpx.Response(200, json={"preferred_username": "carol"})
    )
    books = respx_mock.get(f"{BASE}/api/v1/books").mock(return_value=httpx.Response(200, json=[]))
    _bearer(monkeypatch, None, extra={"x-forwarded-access-token": "proxy-token"})

    async with Client(mcp) as mcp_client:
        # Not trusted: the spoofable proxy header is ignored -> service fallback.
        await mcp_client.call_tool("list_books", {})
        assert login.called
        assert not userinfo.called

        # Trusted (server behind the oauth proxy): the header is the credential.
        monkeypatch.setattr(config, "TRUST_PROXY_HEADERS", True)
        await mcp_client.call_tool("list_books", {})
        assert userinfo.called
        assert books.calls.last.request.headers["Authorization"] == "Bearer proxy-token"


async def test_session_cache_is_bounded(oidc, monkeypatch):
    respx_mock, _registry, _login = oidc
    monkeypatch.setattr(config, "MAX_SESSIONS", 2)
    bounded = SessionRegistry()
    runtime.client._resolver = bounded.resolve
    respx_mock.get(IDP).mock(
        side_effect=lambda req: httpx.Response(
            200, json={"preferred_username": req.headers["Authorization"].removeprefix("Bearer ")}
        )
    )
    respx_mock.get(f"{BASE}/api/v1/books").mock(return_value=httpx.Response(200, json=[]))

    async with Client(mcp) as mcp_client:
        for token in ("t1", "t2", "t3"):
            _bearer(monkeypatch, token)
            await mcp_client.call_tool("list_books", {})

    assert len(bounded._sessions) == 2  # LRU eviction keeps the cache bounded


async def test_ping_reports_the_acting_identity(oidc, monkeypatch):
    respx_mock, _registry, _login = oidc
    respx_mock.get(IDP).mock(return_value=httpx.Response(200, json={"preferred_username": "alice"}))
    respx_mock.get(f"{BASE}/api/v1/healthcheck").mock(
        return_value=httpx.Response(200, json={"data": {"version": "9.9"}})
    )
    respx_mock.get(f"{BASE}/api/v1/books").mock(return_value=httpx.Response(200, json=[{"id": 1}]))
    respx_mock.get(f"{BASE}/api/v1/libraries").mock(return_value=httpx.Response(200, json=[]))
    _bearer(monkeypatch, "alice-oidc-token")

    async with Client(mcp) as mcp_client:
        result = await mcp_client.call_tool("ping", {})

    assert result.data["authenticated"] is True
    assert result.data["user"] == "alice"
    assert result.data["identity"] == {"auth_mode": "oidc", "kind": "oidc", "user": "alice"}
    assert result.data["server_version"] == "9.9"
    assert result.data["book_count"] == 1


async def test_healthcheck_reports_oidc_user_and_overview(oidc, monkeypatch):
    respx_mock, _registry, _login = oidc
    respx_mock.get(IDP).mock(return_value=httpx.Response(200, json={"preferred_username": "alice"}))
    respx_mock.get(f"{BASE}/api/v1/healthcheck").mock(
        return_value=httpx.Response(200, json={"data": {"version": "9.9"}})
    )
    respx_mock.get(f"{BASE}/api/v1/books").mock(
        return_value=httpx.Response(200, json=[{"id": 1, "libraryId": 5}])
    )
    respx_mock.get(f"{BASE}/api/v1/libraries").mock(
        return_value=httpx.Response(200, json=[{"id": 5, "name": "Foreign Affairs"}])
    )
    respx_mock.get(f"{BASE}/api/v1/shelves").mock(return_value=httpx.Response(200, json=[]))
    _bearer(monkeypatch, "alice-oidc-token")

    async with Client(mcp) as mcp_client:
        result = await mcp_client.call_tool("healthcheck", {})

    d = result.data
    assert d["ok"] is True and d["authenticated"] is True
    assert d["user"] == "alice"
    assert d["identity"] == {"auth_mode": "oidc", "kind": "oidc", "user": "alice"}
    assert d["total_books"] == 1
    assert d["libraries"] == [{"id": 5, "name": "Foreign Affairs", "book_count": 1}]
    # The overview ran as alice's session, not the service account.
    books_route = respx_mock.get(f"{BASE}/api/v1/books")
    assert books_route.calls.last.request.headers["Authorization"] == "Bearer alice-oidc-token"


async def test_token_is_never_logged(oidc, monkeypatch, capfd):
    respx_mock, _registry, _login = oidc
    respx_mock.get(IDP).mock(return_value=httpx.Response(200, json={"preferred_username": "alice"}))
    respx_mock.get(f"{BASE}/api/v1/books").mock(return_value=httpx.Response(200, json=[]))
    _bearer(monkeypatch, "alice-oidc-token-SECRET")

    async with Client(mcp) as mcp_client:
        await mcp_client.call_tool("list_books", {})

    captured = capfd.readouterr()
    assert "alice-oidc-token-SECRET" not in captured.out
    assert "alice-oidc-token-SECRET" not in captured.err
