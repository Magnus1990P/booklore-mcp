"""Per-user OIDC sessions (active when BOOKLORE_AUTH_MODE=oidc).

Each MCP HTTP request may carry the caller's OIDC access token — either as the
`Authorization: Bearer` header (e.g. an OpenClaw MCP-server entry forwarding the
chatting user's token) or as `X-Forwarded-Access-Token` injected by a trusted
reverse proxy (BOOKLORE_TRUST_PROXY_HEADERS=true, e.g. oauth2-proxy with
--pass-access-token). The token is validated against the IdP userinfo endpoint
(BOOKLORE_OIDC_USERINFO_URL), optionally checked against BOOKLORE_ALLOWED_USERS,
and then used directly as the Bearer token against BookLore — so every tool call
executes with that user's Grimmory rights (their libraries, shelves, progress).

Requests without a token fall back to the service account when
BOOKLORE_ALLOW_SERVICE_FALLBACK=true (the default); a presented but invalid
token is always rejected, never silently downgraded to the service account.

Sessions are cached per token, keyed by SHA-256 of the token (the raw token is
never stored in a key, never logged) with a bounded size (BOOKLORE_MAX_SESSIONS,
LRU) and an idle TTL (BOOKLORE_SESSION_TTL).
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass
from typing import Any

import httpx
from fastmcp.server.dependencies import get_http_request

from . import config
from .client import BookLoreClient, BookLoreError
from .log import get_logger

log = get_logger("booklore.sessions")

_PROXY_TOKEN_HEADER = "x-forwarded-access-token"


def _extract_token() -> tuple[str | None, str | None]:
    """The bearer token on the current MCP HTTP request, and where it came from.

    Returns (None, None) outside the HTTP transport (stdio) or when no token is
    present. `get_http_request` raises when there is no active HTTP request.
    """
    try:
        request = get_http_request()
    except Exception:
        return None, None
    auth = request.headers.get("authorization")
    if auth and auth.lower().startswith("bearer "):
        token = auth[len("bearer ") :].strip()
        if token:
            return token, "authorization"
    if config.TRUST_PROXY_HEADERS:
        token = request.headers.get(_PROXY_TOKEN_HEADER, "").strip()
        if token:
            return token, _PROXY_TOKEN_HEADER
    return None, None


def _token_key(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass
class _Session:
    client: BookLoreClient
    user: str
    last_used: float


class SessionRegistry:
    """Validates forwarded OIDC tokens and hands out one BookLoreClient per token."""

    def __init__(self) -> None:
        if not config.OIDC_USERINFO_URL:
            raise ValueError(
                "BOOKLORE_OIDC_USERINFO_URL is required when BOOKLORE_AUTH_MODE=oidc "
                "(the forwarded token is validated against it)."
            )
        self._userinfo_url = config.OIDC_USERINFO_URL
        self._username_claim = config.OIDC_USERNAME_CLAIM
        self._allowed = config.ALLOWED_USERS
        self._allow_fallback = config.ALLOW_SERVICE_FALLBACK
        self._ttl = config.SESSION_TTL
        self._max_sessions = max(1, config.MAX_SESSIONS)
        self._sessions: dict[str, _Session] = {}
        self._lock = asyncio.Lock()
        # Separate short-timeout pool for userinfo calls against the IdP.
        self._idp = httpx.AsyncClient(timeout=config.OIDC_USERINFO_TIMEOUT)

    async def _validate(self, token: str, via: str) -> str:
        """Validate the token against the IdP userinfo endpoint; return the username.

        Raises BookLoreError on any failure — a presented token that doesn't
        validate must not fall back to the service account. Never logs the token.
        """
        try:
            resp = await self._idp.get(
                self._userinfo_url, headers={"Authorization": f"Bearer {token}"}
            )
        except httpx.HTTPError as exc:
            raise BookLoreError(
                f"Could not reach the identity provider to validate the session token: {exc}"
            ) from exc
        if resp.status_code != 200:
            raise BookLoreError(
                "The identity provider rejected the session token "
                f"(userinfo -> {resp.status_code}). Re-authenticate in the MCP client "
                "(OpenClaw) to obtain a fresh token."
            )
        try:
            data = resp.json()
        except ValueError as exc:
            raise BookLoreError("Identity provider returned a non-JSON userinfo response.") from exc
        user = data.get(self._username_claim) or data.get("sub")
        if not user:
            raise BookLoreError(
                f"Userinfo response has no {self._username_claim!r} (or 'sub') claim; "
                f"set BOOKLORE_OIDC_USERNAME_CLAIM to the claim that names the user."
            )
        user = str(user)
        if self._allowed and user.lower() not in self._allowed:
            raise BookLoreError(
                f"User {user!r} is not in BOOKLORE_ALLOWED_USERS — access to this "
                "MCP server is denied for this account."
            )
        log.info("oidc session validated", user=user, via=via)
        return user

    def _evict_locked(self) -> list[_Session]:
        """Drop idle-expired sessions, then LRU-evict until there is room for one
        more. Returns the removed sessions; the caller closes their clients."""
        now = time.monotonic()
        removed: list[_Session] = []
        for key in [k for k, s in self._sessions.items() if now - s.last_used > self._ttl]:
            removed.append(self._sessions.pop(key))
        while len(self._sessions) >= self._max_sessions:
            oldest = min(self._sessions, key=lambda k: self._sessions[k].last_used)
            removed.append(self._sessions.pop(oldest))
        return removed

    async def resolve(self) -> BookLoreClient | None:
        """The session client for the current request, or None to use the
        service client (only when no token was presented and fallback is on)."""
        token, via = _extract_token()
        if token is None:
            if not self._allow_fallback:
                raise BookLoreError(
                    "This request carries no session token and the service-account "
                    "fallback is disabled (BOOKLORE_ALLOW_SERVICE_FALLBACK=false). "
                    "Send the caller's OIDC token as a Bearer header."
                )
            return None
        key = _token_key(token)
        session = self._sessions.get(key)
        if session is not None:
            session.last_used = time.monotonic()
            return session.client
        async with self._lock:
            session = self._sessions.get(key)
            if session is not None:
                session.last_used = time.monotonic()
                return session.client
            user = await self._validate(token, via or "unknown")
            for old in self._evict_locked():
                await old.client.close()
            client = BookLoreClient(
                config.BASE_URL,
                username=user,
                password=None,
                timeout=config.TIMEOUT,
                retries=config.RETRIES,
                backoff=config.BACKOFF,
                cache_ttl=config.CACHE_TTL,
                access_token=token,
            )
            self._sessions[key] = _Session(client=client, user=user, last_used=time.monotonic())
            log.info("oidc session started", user=user, via=via, session=key[:8])
            return client

    async def describe_current(self) -> dict[str, Any] | None:
        """Identity of the current request if its session is already cached
        (no validation, no session creation) — for reporting, e.g. ping."""
        token, _via = _extract_token()
        if token is None:
            return None
        session = self._sessions.get(_token_key(token))
        if session is None:
            return None
        return {"kind": "oidc", "user": session.user}

    async def close(self) -> None:
        """Close every session client and the IdP pool (server shutdown)."""
        async with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            await session.client.close()
        await self._idp.aclose()
