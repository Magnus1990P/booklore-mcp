"""The FastMCP application: the shared `mcp` instance, its lifespan, and `main()`.

This module deliberately does NOT import the `tools` package — that would create an
import cycle (every tool module imports `mcp` from here). Tool registration happens as
an import side-effect of the `tools` package, which the package __init__ / __main__
pull in before the server runs.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable, MutableMapping
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastmcp import FastMCP
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import config, runtime
from .log import configure_logging, get_logger

log = get_logger("booklore")

ASGIReceive = Callable[[], Awaitable[MutableMapping[str, Any]]]
ASGISend = Callable[[MutableMapping[str, Any]], Awaitable[None]]


@asynccontextmanager
async def lifespan(_server: FastMCP) -> AsyncIterator[None]:
    """Close the shared HTTP client (and any user sessions) when the server shuts down."""
    try:
        yield
    finally:
        await runtime.close()
        if _oauth_http is not None:
            await _oauth_http.aclose()


mcp = FastMCP(
    name="booklore",
    lifespan=lifespan,
    instructions=(
        "Tools for a self-hosted BookLore library. Book and shelf IDs are not "
        "guessable — use list_books / list_shelves to discover them before "
        "calling tools that take an ID. list_books returns trimmed summaries; "
        "call get_book for the full record including metadata. To set reading "
        "progress you need a book_file_id — read it from get_book's primaryFile."
        + (
            " Calls run as the Grimmory user whose OIDC token the MCP client "
            "sends (service account when no token is present) — call ping to see "
            "the acting identity."
            if config.AUTH_MODE == "oidc"
            else ""
        )
    ),
)


_WELL_KNOWN_PATH = "/.well-known/oauth-protected-resource"
_OAUTH2_PREFIX = "/oauth2"
# AS discovery documents are served on the server's own origin (facade mode).
_AS_WELL_KNOWN = ("/.well-known/oauth-authorization-server", "/.well-known/openid-configuration")

# Lazily created HTTP client for the OAuth facade (upstream discovery fetch +
# /oauth2/* proxy). Separate from the BookLore client — different base.
_oauth_http: httpx.AsyncClient | None = None
# Cache of the upstream AS discovery document (single upstream per process).
_upstream_cfg: dict | None = None
_upstream_cfg_at: float = 0.0
_upstream_cfg_lock = asyncio.Lock()


def _oauth_client() -> httpx.AsyncClient:
    global _oauth_http
    if _oauth_http is None or _oauth_http.is_closed:
        _oauth_http = httpx.AsyncClient(timeout=config.OIDC_USERINFO_TIMEOUT)
    return _oauth_http


def _upstream_as() -> str | None:
    """The upstream IdP authorization server (e.g. Kanidm's
    https://kanidm.example.com/oauth2/openid/<client>): BOOKLORE_OAUTH_AUTHORIZATION_SERVER
    if set, else the BOOKLORE_OIDC_USERINFO_URL with its trailing /userinfo stripped."""
    if config.OAUTH_AUTHORIZATION_SERVER:
        return config.OAUTH_AUTHORIZATION_SERVER.rstrip("/")
    userinfo = (config.OIDC_USERINFO_URL or "").rstrip("/")
    if userinfo.endswith("/userinfo"):
        return userinfo[: -len("/userinfo")]
    return None


async def _upstream_metadata(upstream: str) -> dict | None:
    """The upstream AS discovery document, cached for BOOKLORE_OAUTH_METADATA_TTL."""
    global _upstream_cfg, _upstream_cfg_at
    if (
        _upstream_cfg is not None
        and time.monotonic() - _upstream_cfg_at < config.OAUTH_METADATA_TTL
    ):
        return _upstream_cfg
    async with _upstream_cfg_lock:
        if (
            _upstream_cfg is not None
            and time.monotonic() - _upstream_cfg_at < config.OAUTH_METADATA_TTL
        ):
            return _upstream_cfg
        try:
            resp = await _oauth_client().get(f"{upstream}/.well-known/openid-configuration")
        except httpx.HTTPError as exc:
            log.warning("oauth facade: upstream discovery fetch failed", error=str(exc))
            return None
        if resp.status_code != 200:
            log.warning("oauth facade: upstream discovery -> %s", resp.status_code)
            return None
        _upstream_cfg = resp.json()
        _upstream_cfg_at = time.monotonic()
        return _upstream_cfg


def _facade_base(request: Request) -> str:
    """This server's own origin, as seen by the client (Host header)."""
    return str(request.base_url).rstrip("/")


# RFC 9728 inserts the well-known segment BEFORE the resource path, so clients probe
# both the root form and the path-aware form (/.well-known/oauth-protected-resource/mcp)
# — serve the same document on both.
@mcp.custom_route(_WELL_KNOWN_PATH, methods=["GET"], include_in_schema=False)
@mcp.custom_route(_WELL_KNOWN_PATH + config.MCP_PATH, methods=["GET"], include_in_schema=False)
async def _oauth_protected_resource(request: Request) -> Response:
    """RFC 9728 protected-resource metadata (oidc mode only; 404 otherwise). The
    facade advertises THIS server's origin as the authorization server, so
    same-origin-locked MCP clients run the OAuth flow against us; we proxy the
    actual AS calls to the IdP (see _as_metadata / _oauth_proxy)."""
    if config.AUTH_MODE != "oidc":
        return Response(status_code=404)
    base = _facade_base(request)
    return JSONResponse({"resource": base + config.MCP_PATH, "authorization_servers": [base]})


async def _as_metadata(request: Request) -> Response:
    """AS discovery on our own origin: fetch the upstream IdP's
    openid-configuration, then rewrite it for same-origin clients — `issuer` and
    every endpoint URL on the IdP's HOST become this server's own paths (proxied by
    _oauth_proxy / answered statically for /register), EXCEPT `authorization_endpoint`
    and any `/ui/*` URL, which stay on the IdP because that hop is done by the user's
    browser, not the gateway. token/registration endpoints collapse to our short
    /oauth2/token and /oauth2/register forms; registration_endpoint is added when
    the upstream doc lacks it (we answer /register statically)."""
    upstream = _upstream_as()
    if config.AUTH_MODE != "oidc" or not upstream:
        return Response(status_code=404)
    cfg = await _upstream_metadata(upstream)
    if cfg is None:
        return JSONResponse(
            {"error": "bad_gateway", "detail": "upstream authorization server unreachable"},
            status_code=502,
        )
    base = _facade_base(request)
    up = urlsplit(upstream)
    out = dict(cfg)
    out["issuer"] = base  # SDKs validate issuer against the discovery URL — must be self
    for key, value in list(out.items()):
        if not isinstance(value, str) or "://" not in value:
            continue
        v = urlsplit(value)
        if v.netloc != up.netloc:
            continue  # not on the IdP host — leave alone
        if key == "authorization_endpoint" or "/ui/" in v.path:
            continue  # browser hop — stays on the IdP
        if key == "token_endpoint":
            out[key] = base + _OAUTH2_PREFIX + "/token"
        elif key == "registration_endpoint":
            out[key] = base + _OAUTH2_PREFIX + "/register"
        else:
            out[key] = base + v.path  # keep the IdP path; the proxy maps it back
    if not out.get("registration_endpoint"):
        out["registration_endpoint"] = base + _OAUTH2_PREFIX + "/register"
    return JSONResponse(out)


for _path in _AS_WELL_KNOWN:
    mcp.custom_route(_path, methods=["GET"], include_in_schema=False)(_as_metadata)
    mcp.custom_route(_path + config.MCP_PATH, methods=["GET"], include_in_schema=False)(
        _as_metadata
    )


@mcp.custom_route(_OAUTH2_PREFIX + "/register", methods=["POST"], include_in_schema=False)
async def _oauth_register(request: Request) -> Response:
    """Static client registration (oidc facade): answer with the configured static
    client instead of proxying to the IdP — the gateway SDK just needs a client_id
    and secret. 501 when BOOKLORE_OAUTH_CLIENT_SECRET is not set."""
    if config.AUTH_MODE != "oidc":
        return Response(status_code=404)
    secret = config.OAUTH_CLIENT_SECRET
    if not secret:
        return JSONResponse(
            {
                "error": "server_error",
                "detail": "BOOKLORE_OAUTH_CLIENT_SECRET is not set — cannot issue the client",
            },
            status_code=501,
        )
    try:
        body = await request.json()
        if not isinstance(body, dict):
            body = {}
    except Exception:
        body = {}
    return JSONResponse(
        {
            "client_id": config.OAUTH_CLIENT_ID,
            "client_secret": secret,
            "client_id_issued_at": int(time.time()),
            "client_secret_expires_at": 0,  # never expires
            "client_name": body.get("client_name", config.OAUTH_CLIENT_ID),
            "redirect_uris": body.get("redirect_uris", []),
            "grant_types": body.get("grant_types", ["authorization_code", "refresh_token"]),
            "response_types": body.get("response_types", ["code"]),
            "token_endpoint_auth_method": "client_secret_basic",
            "scope": body.get("scope", "openid profile email"),
        }
    )


@mcp.custom_route(_OAUTH2_PREFIX + "/{path:path}", methods=["GET", "POST"], include_in_schema=False)
async def _oauth_proxy(request: Request) -> Response:
    """Proxy /oauth2/* to the upstream IdP. The target is fixed (the configured AS or
    its host) — only the path suffix varies, and it is sanitized — so this is a
    controlled facade, not open SSRF. Request/response bodies may carry codes and
    tokens: never logged. Mapping:
      /oauth2/token                     -> <IdP origin>/oauth2/token (Kanidm's token
                                           endpoint is host-global, not client-scoped);
                                           if the caller sent no Authorization header,
                                           the static client secret is injected as
                                           client_secret_basic.
      /oauth2/openid/<client>/<path>    -> <IdP origin>/oauth2/openid/<client>/<path>
      /oauth2/<other> (jwks, userinfo)  -> <client AS>/<other>  (client-scoped paths)"""
    upstream = _upstream_as()
    if config.AUTH_MODE != "oidc" or not upstream:
        return Response(status_code=404)
    suffix = str(request.path_params["path"])
    if not suffix or ".." in suffix:
        return Response(status_code=404)
    up = urlsplit(upstream)
    idp_origin = f"{up.scheme}://{up.netloc}"
    if suffix == "token":
        target = f"{idp_origin}{_OAUTH2_PREFIX}/token"
    elif suffix.startswith("openid/"):
        target = f"{idp_origin}{_OAUTH2_PREFIX}/{suffix}"
    else:
        target = f"{upstream}/{suffix}"
    fwd_headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() in {"content-type", "accept", "authorization"}
    }
    if (
        suffix == "token"
        and config.OAUTH_CLIENT_SECRET
        and "authorization" not in {k.lower() for k in fwd_headers}
    ):
        cred = base64.b64encode(
            f"{config.OAUTH_CLIENT_ID}:{config.OAUTH_CLIENT_SECRET}".encode()
        ).decode()
        fwd_headers["authorization"] = f"Basic {cred}"
    body = await request.body()
    try:
        resp = await _oauth_client().request(
            request.method, target, content=body or None, headers=fwd_headers
        )
    except httpx.HTTPError as exc:
        log.warning("oauth facade: upstream call failed", path=suffix, error=str(exc))
        return JSONResponse({"error": "bad_gateway"}, status_code=502)
    resp_headers = {
        k: v
        for k, v in resp.headers.items()
        if k.lower() in {"content-type", "www-authenticate", "cache-control"}
    }
    return Response(content=resp.content, status_code=resp.status_code, headers=resp_headers)


def _has_credentials(scope: MutableMapping[str, Any]) -> bool:
    """Whether the HTTP request carries a bearer token (directly or via a trusted
    proxy header) — if so, no 401 challenge is issued."""
    for key, value in scope.get("headers", []):
        if key.lower() == b"authorization" and value.lower().startswith(b"bearer "):
            return True
        if key.lower() == b"x-forwarded-access-token" and config.TRUST_PROXY_HEADERS:
            return True
    return False


class OAuthChallengeMiddleware:
    """Pure ASGI middleware for the HTTP transport: in oidc mode with the
    service-account fallback disabled, answer requests to the MCP endpoint that
    carry no token with 401 + `WWW-Authenticate: Bearer resource_metadata=…`
    (RFC 9728/6750) pointing at the discovery document — this is what makes an MCP
    client start the OAuth flow against the IdP. With the fallback enabled
    (default), tokenless requests pass through and run as the service account."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(
        self, scope: MutableMapping[str, Any], receive: ASGIReceive, send: ASGISend
    ) -> None:
        if (
            scope["type"] == "http"
            and scope.get("path") == config.MCP_PATH
            and config.AUTH_MODE == "oidc"
            and not config.ALLOW_SERVICE_FALLBACK
            and not _has_credentials(scope)
        ):
            scheme = scope.get("scheme", "http")
            host = next(
                (v.decode() for k, v in scope.get("headers", []) if k.lower() == b"host"),
                f"localhost:{scope.get('server', ('localhost', 8000))[1]}",
            )
            metadata_url = f"{scheme}://{host}{_WELL_KNOWN_PATH}{config.MCP_PATH}"
            body = json.dumps({"error": "unauthorized", "resource_metadata": metadata_url}).encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (
                            b"www-authenticate",
                            f'Bearer resource_metadata="{metadata_url}"'.encode(),
                        ),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


def main() -> None:
    """Console entry point. Transport is selectable via env: defaults to a
    long-lived HTTP server; set MCP_TRANSPORT=stdio for a local process that an
    MCP host (Claude Desktop/Code) launches directly."""
    # Importing the package registers every tool on `mcp` (import side-effect).
    from . import tools  # noqa: F401

    configure_logging()
    transport = os.environ.get("MCP_TRANSPORT", "http")
    if transport == "stdio":
        log.info("starting booklore mcp server", transport="stdio", booklore_url=config.BASE_URL)
        mcp.run()  # stdio
    else:
        host = os.environ.get("MCP_HOST", "127.0.0.1")
        port = int(os.environ.get("MCP_PORT", "8000"))
        path = config.MCP_PATH
        if config.AUTH_MODE == "oidc":
            log.info(
                "oidc auth mode: requests execute as the token's user "
                "(validated via the IdP userinfo endpoint)",
                trust_proxy_headers=config.TRUST_PROXY_HEADERS,
                allow_service_fallback=config.ALLOW_SERVICE_FALLBACK,
                allowed_users=sorted(config.ALLOWED_USERS) or None,
            )
            # The HTTP transport has no MCP-level auth: in oidc mode the token on
            # each request is the credential, so the port must only be reachable
            # through the authenticating proxy (or loopback), never directly.
            if config.TRUST_PROXY_HEADERS and host not in {"127.0.0.1", "::1", "localhost"}:
                log.warning(
                    "BOOKLORE_TRUST_PROXY_HEADERS=true with a non-loopback bind: "
                    "X-Forwarded-Access-Token is client-spoofable — only expose the "
                    "port through the reverse proxy that sets it.",
                    host=host,
                )
            if not config.TRUST_PROXY_HEADERS and host not in {"127.0.0.1", "::1", "localhost"}:
                log.warning(
                    "oidc auth mode on a non-loopback bind: put the server behind the "
                    "oauth proxy / an authenticating gateway, or restrict "
                    "BOOKLORE_ALLOWED_USERS and set BOOKLORE_ALLOW_SERVICE_FALLBACK=false.",
                    host=host,
                )
        log.info(
            "starting booklore mcp server",
            transport="http",
            host=host,
            port=port,
            path=path,
            booklore_url=config.BASE_URL,
        )
        mcp.run(
            transport="http",
            host=host,
            port=port,
            path=path,
            middleware=[Middleware(OAuthChallengeMiddleware)],
        )
