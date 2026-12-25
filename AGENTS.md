# AGENTS.md

Guidance for coding agents (Claude Code and other agent tools) working in this
repository. Human contributors: see [README.md](README.md) and
[CONTRIBUTING.md](CONTRIBUTING.md).

## What this is

A local [MCP](https://modelcontextprotocol.io) server that wraps a self-hosted
**BookLore** instance's REST API (`/api/v1/...`) so an MCP host (Claude Desktop/Code)
can search a library, read and edit metadata, manage shelves, and track reading
progress. It is **single-user by default**: it logs in with the owner's BookLore
credentials (JWT access + refresh, refreshed automatically on a 401); in
`BOOKLORE_AUTH_MODE=oidc` each request instead runs as the user whose forwarded
OIDC token it validates (see `sessions.py`). It runs as a long-lived
**HTTP** server by default, or over **stdio** (`MCP_TRANSPORT=stdio`) for local hosts
that launch it directly.

## Repo layout

```
src/booklore_mcp/        # all application code (src layout)
  config.py              # env-var configuration + ReadStatus literal
  log.py                 # structlog setup (configure_logging / get_logger)
  client.py              # BookLoreClient (auth, retry, cache, static-token + dispatch) + BookLoreError
  sessions.py            # oidc mode: per-token SessionRegistry (userinfo validation, allowlist, bounded cache)
  runtime.py             # the shared, swappable `client` singleton (+ `sessions`, `close()`, `current_identity()`)
  models.py              # Pydantic response models (BookSummary, SearchResult)
  helpers.py             # shared helpers (filtering, metadata patch, summaries)
  app.py                 # the FastMCP instance `mcp`, lifespan, main()
  tools/                 # the MCP tools, grouped by theme (one module each)
    books.py shelves.py reading.py metadata.py search.py series.py stats.py libraries.py
  prompts.py             # @mcp.prompt workflows (e.g. organize_library)
server.py                # thin backwards-compat launcher (exposes `mcp`, runs main())
tests/                   # pytest suite (offline, respx-mocked HTTP)
Dockerfile .dockerignore pyproject.toml uv.lock   # build / packaging
.env.example README.md CONTRIBUTING.md LICENSE    # docs / sample config
```

Key internals to know before editing:

- **The `client` singleton lives in `runtime.py` and is mutable.** Tools and helpers
  must reference it as `runtime.client.<method>()` (via `from . import runtime` /
  `from .. import runtime`), **never** `from .runtime import client`. The test suite
  swaps `runtime.client` wholesale to reset auth/cache state between tests, and a
  direct name-import would not see the swap.
- **Auth modes.** `BOOKLORE_AUTH_MODE=service` (default) logs in once with
  `BOOKLORE_USERNAME`/`BOOKLORE_PASSWORD`. `BOOKLORE_AUTH_MODE=oidc` wires a
  `SessionRegistry` into `client._resolver`: each HTTP request's forwarded OIDC token
  (Authorization header, or `X-Forwarded-Access-Token` when proxy headers are trusted)
  is validated against `BOOKLORE_OIDC_USERINFO_URL` and the call dispatches to a
  per-token session client inside `BookLoreClient._active()` — so tool code keeps
  calling `runtime.client.*` unchanged. Never log tokens (sessions are keyed by
  SHA-256); never read `client._http`/`client._ensure_token` from tools — use the
  public `healthcheck()` / `stream_post()` / `get_*` methods so dispatch applies.
  In oidc mode `app.py` also runs a same-origin OAuth facade (gateway SDKs lock
  OAuth fetches to the MCP server's own origin): RFC 9728 metadata at both
  `/.well-known/oauth-protected-resource` and the path-aware variant advertising
  the server's own origin; AS discovery (`/.well-known/oauth-authorization-server`,
  `/.well-known/openid-configuration`, + `/mcp`-suffixed) fetched from the upstream
  AS (`BOOKLORE_OAUTH_AUTHORIZATION_SERVER` or userinfo URL minus `/userinfo`) and
  rewritten so all IdP-host endpoint URLs point at the facade origin — except
  `authorization_endpoint` and `/ui/*` (browser hop); `token_endpoint`/`registration_endpoint`
  collapse to `/oauth2/token` + `/oauth2/register` (register answered statically from
  `BOOKLORE_OAUTH_CLIENT_ID` — confidential, `client_secret_basic` with the secret from
  `BOOKLORE_OAUTH_CLIENT_SECRET`, when that env is set; public PKCE-only, auth method
  "none", otherwise; token proxied to the IdP's host-global `/oauth2/token` with no
  credential injection — a caller's `Authorization` header is forwarded unchanged),
  other `/oauth2/*` proxied to the upstream AS (fixed target,
  path-sanitized); and, when the service fallback is
  disabled, a 401 + `WWW-Authenticate` challenge on the MCP path via
  `OAuthChallengeMiddleware` — that is what lets a gateway (e.g. OpenClaw) run the
  per-requester OAuth flow.
- **Tools and prompts register by import side-effect.** `tools/__init__.py` imports every
  tool module (each decorates functions with `@mcp.tool`), and the package `__init__.py`
  imports `prompts`. A new tool module must be added to `tools/__init__.py`, and new
  tools to `EXPECTED_TOOLS` in `tests/test_deployment.py`.
- **Writes that an LLM plans go through a preview.** Follow the `dry_run=True` default
  pattern (`normalize_goodreads_ids`, `organize_shelves`, `bulk_update_metadata`):
  preview, let the user approve, then apply. Keep such writes additive. `app.py` must
  not import `tools` (that would create a cycle) — the package `__init__.py` /
  `__main__.py` pulls them in.
- Module layering is one-directional:
  `config,log,models → client → sessions → runtime → helpers → app → tools/*`.

## Running checks

Run the full gate before proposing changes (CI runs the same on Python 3.15, on
pull requests to `main` only — see CICD.md):

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
```

Smoke-test tool registration and discovery via the compat shim:

```bash
uv run fastmcp list server.py       # should list every tool
uv run server.py                    # starts the HTTP server (Ctrl-C to stop)
python -m booklore_mcp              # equivalent module entrypoint
```

## Security & access-control best practices (MCP / API services)

- **Secrets come only from the environment.** `BOOKLORE_USERNAME` / `BOOKLORE_PASSWORD`
  are read from env or a local `.env` (git-ignored). Never hardcode, commit, or log
  credentials; `.env.example` holds placeholders only. `.claude/settings.json` denies
  agent reads of `.env`, keys, and secret files.
- **Bind to loopback by default.** The HTTP transport defaults to `127.0.0.1`. Expose it
  beyond localhost only behind a reverse proxy or equivalent network controls (the
  Docker image binds `0.0.0.0` on purpose — the container's published port and proxy
  gate exposure).
- **Least privilege & safe writes.** The server acts with the BookLore user's full
  rights. Keep destructive tools annotated with `destructiveHint` (and `idempotentHint`
  where the operation is safe to repeat), validate IDs/inputs before write calls, and
  prefer additive operations (e.g. `add_to_shelves`) over wholesale replacement.
- **Don't leak auth in logs.** Keep timeouts and retries bounded (`BOOKLORE_TIMEOUT`,
  `BOOKLORE_RETRIES`, `BOOKLORE_BACKOFF`); never log bearer tokens or request bodies
  that carry them. In oidc mode this includes forwarded OIDC tokens: log the resolved
  username and the session key prefix only.
- **oidc mode exposure.** The forwarded token is the credential — keep the HTTP
  transport on loopback or behind the authenticating proxy. `BOOKLORE_TRUST_PROXY_HEADERS`
  must only be enabled when the port is reachable *only* through the proxy that sets
  `X-Forwarded-Access-Token` (the header is client-spoofable otherwise); `app.main()`
  warns when it's combined with a non-loopback bind. Use `BOOKLORE_ALLOWED_USERS` +
  `BOOKLORE_ALLOW_SERVICE_FALLBACK=false` to restrict who can use the server at all.
- **Supply chain & runtime.** Keep `uv.lock` pinned; the CI `pip-audit` job scans
  dependencies. The container runs as the non-root `app` user — keep it that way.
- **Security audits.** `.claude/agents/security-auditor.md` is a read-only Claude Code
  subagent that runs the local scanners and audits the areas above, then reports ranked
  findings. Ask Claude Code to "use the security-auditor agent" on the repo or on a change.

## Documentation & information best practices

- **Tool docstrings are model-facing context, not just human docs.** Each tool's
  docstring, `title`, and annotations become the description an LLM reads to decide how
  to call it — keep them accurate, specific, and unambiguous, and update them in the
  same change that alters behavior.
- **Keep docs in sync with code.** When you add/rename/remove a tool or env var, update
  the README tool table, this file, and `CONTRIBUTING.md` together. When you change
  `.github/workflows/` or the release flow, update `CICD.md` (CI validates on
  develop/main/PRs/tags and never publishes; `release.yml` publishes the GHCR image
  on merge to `main`).
- **Document configuration.** Every env var should have a documented purpose and default
  (see `config.py` and the README environment table).
- **Logging over prints.** Use the structured logger from `log.py`; everything goes to
  **stderr** so the stdio transport's stdout stays a clean JSON-RPC stream.
