# CI/CD and releases

Two GitHub Actions pipelines cover the repo. **CI validates, the release
pipeline publishes** — no pull request can ever push a container image.

| Pipeline | File | Triggers | What it does |
|---|---|---|---|
| CI | `.github/workflows/ci.yml` | push to `main` or `develop`, pull requests to `main`, pushes of `v*` tags | lint, format check, mypy, pytest (Python 3.12 / 3.13 / 3.14), `pip-audit` dependency scan, Docker build + smoke test. Never publishes. |
| Release | `.github/workflows/release.yml` | push to `main` (i.e. a merged PR) | verifies the release tag, builds the multi-arch image, pushes it to GHCR |

## The flow: commit to release

```
develop ──commit──▶ tag vX.Y.Z ──▶ PR develop → main ──▶ merge ──▶ push to main ──▶ release pipeline ──▶ GHCR image
```

1. **Commit to `develop`.** Day-to-day work lands on `develop` (pushes there run
   the CI pipeline). Dependabot's update PRs (Python deps via `uv.lock`, Dockerfile
   base image) also target `develop` — see `.github/dependabot.yml`. When the
   change is release-ready, bump `version` in `pyproject.toml` on `develop` and
   commit that too.
2. **Tag and commit the tag.** The tag must match the `pyproject.toml` version —
   CI enforces this on tag pushes and the release pipeline re-checks it:

   ```bash
   git tag v0.2.0                 # version in pyproject.toml must be 0.2.0
   git push origin develop v0.2.0
   ```

3. **Create a pull request to `main`** (`develop` → `main`). The CI pipeline runs
   on the PR: lint + format, mypy, tests on 3.12–3.14, `pip-audit`, and a Docker
   build + smoke test (the image must run as the non-root `app` user, every tool
   must register, and the HTTP transport must answer an MCP `initialize`).
   Superseded PR runs are cancelled; the merge itself is never interrupted.
4. **Merge into `main`.** The merge pushes to `main`, which triggers the
   **release pipeline** (`release.yml`). It verifies that tag `vX.Y.Z` exists,
   then builds `linux/amd64` + `linux/arm64` (QEMU + Buildx) and pushes the image
   to `ghcr.io/<owner>/booklore-mcp` (forks publish under their own owner).

## Published image tags

For `pyproject.toml` version `0.2.0` pushed to `main`, the image is published as:

- `ghcr.io/<owner>/booklore-mcp:0.2.0`
- `ghcr.io/<owner>/booklore-mcp:0.2`
- `ghcr.io/<owner>/booklore-mcp:sha-<short-sha>`
- `ghcr.io/<owner>/booklore-mcp:latest` — **stable releases only**; a pre-release
  (`v0.3.0-rc1`) gets only its exact version, `0.3`, and `sha-*`, so `latest`
  always means the newest stable release.

Pull it and run it (credentials are passed at runtime, never baked into the image):

```bash
docker pull ghcr.io/<owner>/booklore-mcp:latest
docker run --rm --env-file .env -p 127.0.0.1:8000:8000 ghcr.io/<owner>/booklore-mcp:latest
```

Build locally instead with `docker build -t booklore-mcp .`.

## Pipeline details and guarantees

- **Least-privilege permissions.** Both workflows default to `contents: read`;
  only the release job gets `packages: write` (GHCR publish). Actions are pinned
  to exact versions, and `uv.lock` is always used with `--frozen` (CI also runs
  `uv lock --check` so a `pyproject.toml` edit can't leave the lockfile stale).
- **Pull requests never publish.** `ci.yml` has no `packages: write` and no
  push step at all; only `release.yml`, triggered by a push to `main`, can push
  an image.
- **Tag/version consistency.** A `v*` tag whose number differs from
  `pyproject.toml` fails CI; the release pipeline fails if the matching tag is
  missing — so a merge to `main` without a proper release tag produces no image.
- **Dependency scanning.** The `audit` job exports the locked production
  dependencies and runs `pip-audit` against the vulnerability databases.
- **Smoke test.** Every CI run builds the image and checks it runs as non-root,
  registers all tools, and serves an MCP `initialize` over HTTP — a broken image
  fails the PR before it can merge.
- **Concurrency.** PR runs cancel each other when superseded; `main`, `develop`,
  tag, and release runs are never cancelled mid-flight (an interrupted push
  would leave a half-written image manifest).

## Local gate

Run the same checks CI runs before pushing:

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
uv run fastmcp list server.py   # every tool registers
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the dev loop and testing conventions.
