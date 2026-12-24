"""The FastMCP application: the shared `mcp` instance, its lifespan, and `main()`.

This module deliberately does NOT import the `tools` package — that would create an
import cycle (every tool module imports `mcp` from here). Tool registration happens as
an import side-effect of the `tools` package, which the package __init__ / __main__
pull in before the server runs.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastmcp import FastMCP

from . import config, runtime
from .log import configure_logging, get_logger

log = get_logger("booklore")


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
        path = os.environ.get("MCP_PATH", "/mcp")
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
        mcp.run(transport="http", host=host, port=port, path=path)
