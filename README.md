# BookLore MCP server

A local [MCP](https://modelcontextprotocol.io) server that wraps a self-hosted
**BookLore** (Grimmory) instance's REST API so an LLM can search your library, read
and edit metadata, manage shelves, and track reading progress.

Runs as a long-lived **HTTP** server (default) or over **stdio**. By default it is
single-user — one BookLore login (JWT, auto-refreshed) — but can run in **OIDC
mode**, where each MCP request executes as the user whose OIDC token the MCP client
(e.g. OpenClaw) forwards (see below).

## Quick start

```bash
cd booklore-mcp
uv sync                 # creates .venv (uv run auto-syncs anyway)
cp .env.example .env    # then edit: BookLore URL + credentials
set -a && source .env && set +a
uv run server.py        # serves streamable-HTTP MCP at http://127.0.0.1:8000/mcp
```

stdio instead of HTTP: `MCP_TRANSPORT=stdio uv run server.py`. Entry points
`uv run booklore-mcp` and `uv run python -m booklore_mcp` are equivalent to
`uv run server.py`.

> **Security:** the HTTP endpoint has no auth of its own and acts with your BookLore
> credentials — anyone who can reach the port controls your library. Keep the default
> `127.0.0.1` bind; only set `MCP_HOST=0.0.0.0` behind a reverse proxy that adds TLS +
> authentication.

## Configuration

All via environment (or `.env`; see `.env.example`):

| Var | Default | Purpose |
|---|---|---|
| `BOOKLORE_URL` | `http://localhost:6060` | BookLore base URL |
| `BOOKLORE_USERNAME` / `BOOKLORE_PASSWORD` | — | service-account login |
| `BOOKLORE_TIMEOUT` | `120` | per-request timeout (s); metadata writes regenerate covers and can be slow |
| `BOOKLORE_RETRIES` / `BOOKLORE_BACKOFF` | `2` / `0.5` | retries + backoff for timeouts, 429/5xx |
| `BOOKLORE_CACHE_TTL` | `60` | cache TTL (s) for the full book list; any book write invalidates it (`0` disables) |
| `BOOKLORE_BULK_CONCURRENCY` | `1` | max concurrent per-book ops in `bulk_update_metadata` (keep 1 when patches share new tags/categories — shared unique rows conflict) |
| `MCP_TRANSPORT` / `MCP_HOST` / `MCP_PORT` / `MCP_PATH` | `http` / `127.0.0.1` / `8000` / `/mcp` | transport and bind |
| `LOG_LEVEL` / `LOG_FORMAT` | `INFO` / `console` | structlog; logs go to **stderr** (stdout stays a clean JSON-RPC stream); the Docker image defaults to `LOG_FORMAT=json` |

### Multi-user (OIDC) mode

Set `BOOKLORE_AUTH_MODE=oidc` to run each MCP request as the user whose OIDC token
arrives with it (e.g. the user chatting with your OpenClaw bot, federated through
Kanidm), instead of the single service account:

| Var | Default | Purpose |
|---|---|---|
| `BOOKLORE_AUTH_MODE` | `service` | `service` = one account for all requests; `oidc` = per-request user |
| `BOOKLORE_OIDC_USERINFO_URL` | — | **required in oidc mode**; forwarded tokens are validated against it (e.g. Kanidm `https://kanidm.example.com/oauth2/openid/<client>/userinfo`) |
| `BOOKLORE_OIDC_USERNAME_CLAIM` | `preferred_username` | userinfo claim naming the user (falls back to `sub`) |
| `BOOKLORE_OIDC_USERINFO_TIMEOUT` | `10` | userinfo call timeout (s) |
| `BOOKLORE_TRUST_PROXY_HEADERS` | `false` | also accept `X-Forwarded-Access-Token` (oauth2-proxy `--pass-access-token`) — only when the port is reachable *only* through that proxy; the header is spoofable otherwise |
| `BOOKLORE_ALLOWED_USERS` | empty | comma-separated allowlist; any other valid token is rejected before any BookLore call (server-side "only these OpenClaw users may use the agent") |
| `BOOKLORE_ALLOW_SERVICE_FALLBACK` | `true` | requests without a token run as the service account (your admin account for library-wide jobs); `false` requires a token on every request. An invalid *presented* token is always rejected, never downgraded |
| `BOOKLORE_SESSION_TTL` / `BOOKLORE_MAX_SESSIONS` | `3600` / `64` | per-token session cache bounds (idle TTL s, LRU); tokens are keyed by SHA-256 and never logged |
| `BOOKLORE_OAUTH_AUTHORIZATION_SERVER` | derived from `BOOKLORE_OIDC_USERINFO_URL` (minus `/userinfo`) | upstream IdP authorization server the facade fetches discovery from and proxies to (below) |
| `BOOKLORE_OAUTH_CLIENT_ID` | `openclaw-mcp` | static client id handed out at `/oauth2/register` |
| `BOOKLORE_OAUTH_CLIENT_SECRET` | empty | when set, `/oauth2/register` answers a **confidential** client (echoes `client_secret`, `token_endpoint_auth_method: "client_secret_basic"`); the gateway sends the secret on the HTTPS token call, which the `/oauth2/*` proxy forwards unchanged. Unset = public PKCE-only client (`"none"`) |
| `BOOKLORE_OAUTH_METADATA_TTL` | `300` | cache TTL (s) for the upstream AS discovery document |

**OAuth facade (for gateways like OpenClaw).** In oidc mode the HTTP transport acts
as a **same-origin authorization-server facade**, because gateway SDKs lock every
OAuth fetch to the MCP server's own origin (SSRF policy):

- `GET /.well-known/oauth-protected-resource` **and** the path-aware
  `…/oauth-protected-resource/mcp` (RFC 9728) return
  `{"resource": "<this server>/mcp", "authorization_servers": ["<this server's own origin>"]}`
  (404 in service mode);
- `GET /.well-known/oauth-authorization-server` and `/.well-known/openid-configuration`
  (plus their `/mcp`-suffixed variants) serve the **upstream IdP's** discovery
  document fetched server-side from
  `BOOKLORE_OAUTH_AUTHORIZATION_SERVER` (default: `BOOKLORE_OIDC_USERINFO_URL` minus
  `/userinfo`), rewritten so `issuer` and **every endpoint URL on the IdP's host**
  point at this server's own origin (full IdP path preserved) — except
  `authorization_endpoint` and `/ui/*` URLs, which stay on the IdP (browser hop).
  `token_endpoint`/`registration_endpoint` collapse to the short `/oauth2/token` and
  `/oauth2/register` forms, and `registration_endpoint` is added when the upstream
  doc lacks it. Upstream doc cached for `BOOKLORE_OAUTH_METADATA_TTL` (default `300`s);
- `POST /oauth2/register` answers **statically** with the configured client
  (`BOOKLORE_OAUTH_CLIENT_ID`, default `openclaw-mcp`) instead of proxying dynamic
  registration (Kanidm has no DCR). **Confidential** when `BOOKLORE_OAUTH_CLIENT_SECRET`
  is set: the answer echoes `client_secret` (`client_secret_expires_at: 0`) with
  `token_endpoint_auth_method: "client_secret_basic"`, and the gateway sends the
  secret on the HTTPS token call, which the proxy forwards unchanged. **Public,
  PKCE-only** otherwise (no `client_secret`, `"none"`) — deliberate: gateway SDKs
  refuse to send credentials to a non-HTTPS token endpoint, and in-cluster traffic
  is plain HTTP, so with no secret in play the token request carries no credentials;
- `POST /oauth2/token` is proxied to the IdP's **host-global** `/oauth2/token` (not the
  client-scoped AS path); the facade never injects credentials — a caller-supplied
  `Authorization` header (client_secret_basic) is forwarded unchanged; other
  `/oauth2/*` paths (jwks, userinfo, full `openid/<client>/…` paths) are proxied to
  the upstream AS (fixed target, path-sanitized — a controlled facade, not open SSRF);
- when `BOOKLORE_ALLOW_SERVICE_FALLBACK=false`, `/mcp` answers tokenless requests
  with `401` + `WWW-Authenticate: Bearer resource_metadata=…`, which starts the
  client's OAuth flow. With the fallback enabled (default), tokenless requests
  pass through as the service account and no challenge is issued.

> **Audience caveat:** the token the gateway obtains is for the IdP client it
> registered (e.g. `openclaw`), but Grimmory may trust only its own client's
> issuer/audience. If Grimmory 401s the forwarded token, either relax its audience
> check or point `BOOKLORE_OAUTH_AUTHORIZATION_SERVER` at the `grimmory` client so
> the flow mints a Grimmory-audience token.

The token source is the request's `Authorization: Bearer` header (set it in the MCP
client config, e.g. OpenClaw's MCP-server entry) or the trusted proxy header above.
It is then used directly as the Bearer credential against BookLore, so every call
lands in that user's Grimmory session — **this requires Grimmory to accept
IdP-issued access tokens on `/api/v1`**. Call `healthcheck` (or `ping`) to see the
acting identity (`user` / `identity.kind: oidc | service-fallback`).

> **Security:** in OIDC mode the forwarded token *is* the credential. Keep the
> endpoint on loopback or behind the authenticating proxy, and combine
> `BOOKLORE_ALLOWED_USERS` with `BOOKLORE_ALLOW_SERVICE_FALLBACK=false` to lock down
> who can reach it.

## Tools

| Tool | Kind | What it does |
|---|---|---|
| `search_books` | read | Search/filter the library (text query; tags, categories, authors, shelves, **missing fields**), sorted + paginated |
| `list_books` | read | Fast keyword lookup returning trimmed summaries — the quickest way to find a book id |
| `get_book` | read | Full record + metadata for one book |
| `list_shelves` / `get_shelf_books` | read | All shelves / books on a shelf |
| `get_recommendations` | read | Books similar to a given one |
| `list_authors` / `books_by_author` | read | Distinct authors with counts / books by one author (with "did you mean" on a miss) |
| `search_titles` | read | Typo-tolerant search over title, subtitle, series, tags; reports `matched_on` + `score` |
| `match_books` | read | Resolve `{title, author}` rows (e.g. a Goodreads CSV) to book ids |
| `list_genres` / `books_by_genre` | read | Categories with counts / books in a genre |
| `find_series_gaps` | read | Missing volumes/issues in owned series |
| `get_reading_stats` | read | Counts by read status + average rating |
| `export_library` | read | Export library (or shelf) as JSON/CSV with field projection |
| `find_duplicates` | read | Group duplicates via BookLore's native detection |
| `list_libraries` / `refresh_library` / `bookdrop_rescan` | read / write / write | Libraries + paths / rescan a library / rescan bookdrop |
| `ping` / `healthcheck` | read | Liveness + auth probe; `healthcheck` is the whoami: acting username + per-library book counts, totals, shelf count, server version |
| `isbn_lookup` / `fetch_metadata_candidates` | read | External-provider metadata lookup / candidates with per-provider `ok`/`empty`/`disabled` status (review, then apply) |
| `update_book_metadata` | write | Edit arbitrary metadata — defaults to `REPLACE_WHEN_PROVIDED` (writes only included fields); `clear_fields` nulls single fields; `REPLACE_ALL` wipes omitted fields |
| `edit_basic_metadata` | write | Set the common fields in one call — authors, title, subtitle, series (name/index/total), language, genres, OpenLibrary id, ASIN, Goodreads id, pages, publisher, published date, content rating, age rating (validated) |
| `add_tags` / `remove_tags` / `add_categories` / `remove_categories` | write | Idempotent additive merges |
| `bulk_update_metadata` | write | Per-book patches across many books; `dry_run=true` (default) previews the exact per-book changes without writing |
| `bulk_set_read_status` | write | Set reading status in bulk |
| `set_field_locks` | write | Lock fields so curated values survive a metadata refresh |
| `set_read_status` / `set_personal_rating` | write | Reading status / your rating |
| `assign_shelves` / `add_to_shelves` / `remove_from_shelves` | write | Set / additively add / remove shelf membership |
| `organize_shelves` | write | File books into shelves from a plan — `dry_run` preview first, additive only (driven by the `organize_library` prompt) |
| `create_shelf` / `delete_shelf` | write | Create / delete a shelf (destructive) |
| `set_reading_progress` / `reset_progress` | write | Record / clear reading position for a book file |

Notes: bulk enrichment = `search_books` (try the `missing` filter) + additive
`add_tags`/`add_categories`/`bulk_update_metadata` (preview first, then apply).
"Kind" (book / comic / audiobook) comes from the primary file type and is filterable
in `search_books` / `search_titles` / `books_by_genre` / `find_series_gaps`.

## Run with Docker

```bash
docker pull ghcr.io/magnus1990p/booklore-mcp:latest
docker run --rm --env-file .env -p 127.0.0.1:8000:8000 ghcr.io/magnus1990p/booklore-mcp:latest
```

The image binds `0.0.0.0` inside the container; exposure is controlled by the
published port, so map it to loopback (`-p 127.0.0.1:8000:8000`) unless a reverse
proxy with TLS + auth fronts it. Credentials come from `--env-file .env` (or `-e
BOOKLORE_URL=…` etc.) at runtime — never baked into the image. Point `BOOKLORE_URL`
at your BookLore over a shared Docker network / `host.docker.internal`, not
`localhost`. Build locally with `docker build -t booklore-mcp .`.

How images are built and published (CI/release pipelines, tagging flow) is
documented in [CICD.md](CICD.md).

## Connect a client

**Claude Code** — HTTP: `claude mcp add --transport http booklore http://127.0.0.1:8000/mcp`
(after starting the server), or stdio, which Claude launches itself:

```bash
claude mcp add booklore --scope user \
  --env MCP_TRANSPORT=stdio --env BOOKLORE_URL=http://localhost:6060 \
  --env BOOKLORE_USERNAME=you --env BOOKLORE_PASSWORD=secret \
  -- uv --directory /absolute/path/to/booklore-mcp run server.py
```

**Claude Desktop** — pin `MCP_TRANSPORT=stdio` in `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "booklore": {
      "command": "uv",
      "args": ["--directory", "/abs/path/to/booklore-mcp", "run", "server.py"],
      "env": {
        "MCP_TRANSPORT": "stdio",
        "BOOKLORE_URL": "http://localhost:6060",
        "BOOKLORE_USERNAME": "you",
        "BOOKLORE_PASSWORD": "secret"
      }
    }
  }
}
```

**Open WebUI** consumes OpenAPI tool servers, not MCP — bridge with
[`mcpo`](https://github.com/open-webui/mcpo):

```bash
uvx mcpo --port 9000 --server-type streamable-http -- http://127.0.0.1:8000/mcp
# or let mcpo launch it over stdio:
uvx mcpo --port 9000 -e MCP_TRANSPORT=stdio -e BOOKLORE_URL=http://localhost:6060 \
  -e BOOKLORE_USERNAME=you -e BOOKLORE_PASSWORD=secret \
  -- uv --directory /abs/path/to/booklore-mcp run server.py
```

Then add an OpenAPI tool server at `http://localhost:9000` (check
`http://localhost:9000/docs`; use a free port if 8000 is taken).

## Develop

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest   # the CI gate
uv run fastmcp list server.py                                    # every tool registers
uv run fastmcp call server.py list_books query=tolkien          # live check (load .env first)
```

Tests are fully offline (respx mocks the BookLore API). See
[CONTRIBUTING.md](CONTRIBUTING.md) for conventions and [CICD.md](CICD.md) for the
CI/release flow.

## License

[MIT](LICENSE) © Willian Paixão
