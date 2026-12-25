"""Configuration for the BookLore MCP server, read from the environment.

Imported for its side-effect-free module-level constants; everything is resolved
once at import time. Tests set the relevant variables *before* importing the package
(see tests/conftest.py).
"""

from __future__ import annotations

import os
from typing import Literal


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


# --- Configuration (from environment) --------------------------------------

BASE_URL = os.environ.get("BOOKLORE_URL", "http://localhost:6060").rstrip("/")
USERNAME = os.environ.get("BOOKLORE_USERNAME")
PASSWORD = os.environ.get("BOOKLORE_PASSWORD")
# Who the MCP server acts as. "service" (default): the single BOOKLORE_USERNAME
# account for every request — the original behavior. "oidc": each MCP HTTP
# request may carry the caller's OIDC access token (Authorization: Bearer, or
# X-Forwarded-Access-Token when TRUST_PROXY_HEADERS is on) and is then executed
# against BookLore as that user; requests without a token fall back to the
# service account when ALLOW_SERVICE_FALLBACK is on.
AUTH_MODE = os.environ.get("BOOKLORE_AUTH_MODE", "service").strip().lower()
# Trust X-Forwarded-Access-Token from a reverse proxy (oauth2-proxy with
# --pass-access-token). Only enable when the server is reachable ONLY through
# that proxy — the header is client-spoofable otherwise.
TRUST_PROXY_HEADERS = _env_bool("BOOKLORE_TRUST_PROXY_HEADERS", False)
# OIDC userinfo endpoint used to validate forwarded tokens and resolve the
# username (required when AUTH_MODE=oidc). E.g. Kanidm:
# https://kanidm.example.com/oauth2/openid/<client>/userinfo
OIDC_USERINFO_URL = os.environ.get("BOOKLORE_OIDC_USERINFO_URL")
# Claim in the userinfo response that names the user.
OIDC_USERNAME_CLAIM = os.environ.get("BOOKLORE_OIDC_USERNAME_CLAIM", "preferred_username")
# Seconds to call the userinfo endpoint (kept short and separate from TIMEOUT).
OIDC_USERINFO_TIMEOUT = float(os.environ.get("BOOKLORE_OIDC_USERINFO_TIMEOUT", "10"))
# Optional comma-separated allowlist of usernames (lowercased) that may use this
# server in oidc mode. Empty = any valid IdP token is accepted.
ALLOWED_USERS = frozenset(
    u.strip().lower() for u in os.environ.get("BOOKLORE_ALLOWED_USERS", "").split(",") if u.strip()
)
# In oidc mode, allow requests without a token to run as the service account.
ALLOW_SERVICE_FALLBACK = _env_bool("BOOKLORE_ALLOW_SERVICE_FALLBACK", True)
# Per-token session cache bounds (oidc mode): idle TTL in seconds and max
# concurrent sessions (LRU eviction) — keeps memory bounded and limits how many
# distinct tokens can be probed.
SESSION_TTL = float(os.environ.get("BOOKLORE_SESSION_TTL", "3600"))
MAX_SESSIONS = int(os.environ.get("BOOKLORE_MAX_SESSIONS", "64"))
# OAuth facade (oidc mode): the UPSTREAM IdP authorization server, e.g. Kanidm's
# https://kanidm.example.com/oauth2/openid/<client>. The MCP server serves
# AS metadata on its OWN origin (rewritten from this upstream's discovery doc)
# and proxies /oauth2/* to it, so same-origin-locked MCP clients can run the
# flow. Defaults to BOOKLORE_OIDC_USERINFO_URL with the trailing /userinfo
# stripped. The protected-resource doc advertises the server's own origin.
OAUTH_AUTHORIZATION_SERVER = os.environ.get("BOOKLORE_OAUTH_AUTHORIZATION_SERVER")
# Cache TTL (seconds) for the upstream AS discovery document.
OAUTH_METADATA_TTL = float(os.environ.get("BOOKLORE_OAUTH_METADATA_TTL", "300"))
# Static OAuth client the facade hands out at /oauth2/register (instead of
# proxying dynamic registration — Kanidm has no DCR). Confidential when
# BOOKLORE_OAUTH_CLIENT_SECRET is set: the register answer then includes the
# secret with token_endpoint_auth_method "client_secret_basic", and the gateway
# sends it on the HTTPS token call, which the /oauth2/* proxy forwards unchanged.
# Unset = public, PKCE-only (no secret, auth method "none") — gateway SDKs refuse
# to send credentials to a non-HTTPS token endpoint, and in-cluster traffic is
# plain HTTP.
OAUTH_CLIENT_ID = os.environ.get("BOOKLORE_OAUTH_CLIENT_ID", "openclaw-mcp")
OAUTH_CLIENT_SECRET = os.environ.get("BOOKLORE_OAUTH_CLIENT_SECRET")
# MCP endpoint path (also where the 401 + WWW-Authenticate challenge is issued).
MCP_PATH = os.environ.get("MCP_PATH", "/mcp")
# Per-request timeout (seconds). Metadata writes regenerate covers server-side and
# can be slow, so default generously; override with BOOKLORE_TIMEOUT.
TIMEOUT = float(os.environ.get("BOOKLORE_TIMEOUT", "120"))
# Retries (with exponential backoff) for transient failures: timeouts and 429/5xx.
RETRIES = int(os.environ.get("BOOKLORE_RETRIES", "2"))
BACKOFF = float(os.environ.get("BOOKLORE_BACKOFF", "0.5"))
# Seconds to cache the full book list (shared by the search/stats/export tools);
# 0 disables caching. Any write to /api/v1/books invalidates it immediately.
CACHE_TTL = float(os.environ.get("BOOKLORE_CACHE_TTL", "60"))
# Max concurrent per-book operations in bulk_update_metadata. Defaults to 1
# (sequential): BookLore stores tags/categories as shared rows with a UNIQUE name,
# so concurrently adding the SAME new tag to several books trips a data-conflict
# (HTTP 400). Raise this only when per-book patches don't share new tags/categories.
BULK_CONCURRENCY = int(os.environ.get("BOOKLORE_BULK_CONCURRENCY", "1"))

ReadStatus = Literal[
    "UNREAD",
    "READING",
    "RE_READING",
    "READ",
    "PARTIALLY_READ",
    "PAUSED",
    "WONT_READ",
    "ABANDONED",
    "UNSET",
]
