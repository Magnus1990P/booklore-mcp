"""The FastMCP application: the shared `mcp` instance, its lifespan, and `main()`.

This module deliberately does NOT import the `tools` package — that would create an
import cycle (every tool module imports `mcp` from here). Tool registration happens as
an import side-effect of the `tools` package, which the package __init__ / __main__
pull in before the server runs.
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator, Awaitable, Callable, MutableMapping
from contextlib import asynccontextmanager
from typing import Any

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


def _authorization_server() -> str | None:
    """The OAuth authorization server to advertise in the protected-resource
    metadata: BOOKLORE_OAUTH_AUTHORIZATION_SERVER if set, else the
    BOOKLORE_OIDC_USERINFO_URL with its trailing /userinfo stripped."""
    if config.OAUTH_AUTHORIZATION_SERVER:
        return config.OAUTH_AUTHORIZATION_SERVER.rstrip("/")
    userinfo = (config.OIDC_USERINFO_URL or "").rstrip("/")
    if userinfo.endswith("/userinfo"):
        return userinfo[: -len("/userinfo")]
    return None


# RFC 9728 inserts the well-known segment BEFORE the resource path, so clients probe
# both the root form and the path-aware form (/.well-known/oauth-protected-resource/mcp)
# — serve the same document on both.
@mcp.custom_route(_WELL_KNOWN_PATH, methods=["GET"], include_in_schema=False)
@mcp.custom_route(_WELL_KNOWN_PATH + config.MCP_PATH, methods=["GET"], include_in_schema=False)
async def _oauth_protected_resource(request: Request) -> Response:
    """RFC 9728 protected-resource metadata (oidc mode only; 404 otherwise): tells
    MCP clients which authorization server to run the OAuth flow against, so a
    gateway can do per-requester sign-in against the IdP (e.g. Kanidm)."""
    as_url = _authorization_server()
    if config.AUTH_MODE != "oidc" or not as_url:
        return Response(status_code=404)
    resource = str(request.base_url).rstrip("/") + config.MCP_PATH
    return JSONResponse({"resource": resource, "authorization_servers": [as_url]})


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
