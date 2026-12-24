"""The shared BookLore client singleton.

`client` is a *mutable module attribute* on purpose. Everything that talks to BookLore
must reach it through this module — `from . import runtime` (or `from .. import runtime`
in the tools package) and then `runtime.client.<method>()` — and must NOT do
`from .runtime import client`. The test suite swaps `runtime.client` wholesale to reset
auth/cache state between tests; a direct name-import would bind the old object and never
see the swap.

In oidc auth mode (BOOKLORE_AUTH_MODE=oidc) a `SessionRegistry` is built here and wired
into the client as its `_resolver`, so every `runtime.client.<method>()` transparently
dispatches to the per-request user session (or falls back to this service client when
the request carries no token and fallback is allowed).
"""

from __future__ import annotations

from typing import Any

from . import config
from .client import BookLoreClient
from .sessions import SessionRegistry

if config.AUTH_MODE not in {"service", "oidc"}:
    raise ValueError(f"BOOKLORE_AUTH_MODE must be 'service' or 'oidc', got {config.AUTH_MODE!r}.")

client = BookLoreClient(
    config.BASE_URL,
    config.USERNAME,
    config.PASSWORD,
    timeout=config.TIMEOUT,
    retries=config.RETRIES,
    backoff=config.BACKOFF,
    cache_ttl=config.CACHE_TTL,
)

# Per-user session registry, only in oidc mode. `runtime.sessions` is likewise mutable
# so tests can swap it alongside `runtime.client`.
sessions: SessionRegistry | None = None
if config.AUTH_MODE == "oidc":
    sessions = SessionRegistry()
    client._resolver = sessions.resolve


async def close() -> None:
    """Close the shared client and (in oidc mode) every cached user session."""
    await client.close()
    if sessions is not None:
        await sessions.close()


async def current_identity() -> dict[str, Any]:
    """Who the current request acts as: the per-user OIDC session when one is
    resolved, else the service account. Used by tools (ping) to report identity."""
    if config.AUTH_MODE == "oidc" and sessions is not None:
        info = await sessions.describe_current()
        if info is not None:
            return {"auth_mode": "oidc", **info}
        return {"auth_mode": "oidc", "kind": "service-fallback", "user": config.USERNAME}
    return {"auth_mode": "service", "kind": "service", "user": config.USERNAME}
