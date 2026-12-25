# CI/CD and releases

Two GitHub Actions pipelines cover the repo. **CI validates, the release
pipeline publishes** — no pull request can ever push a container image.

| Pipeline | File | Triggers | What it does |
|---|---|---|---|
| CI | `.github/workflows/ci.yml` | **pull requests to `main` only** (plus manual `workflow_dispatch`) — pushes and tags do not run CI | lint, format check, mypy, pytest on **Python 3.15** (the single standardised version), `pip-audit` dependency scan, Docker build + smoke test. Never publishes. |
| Release | `.github/workflows/release.yml` | push to `main` (i.e. a merged PR) | verifies the release tag, builds the multi-arch image, pushes it to GHCR, and comments the published tags on the merged PR |

## Required checks: merging to `main`

CI runs only on pull requests, so merge gating is enforced by **branch
protection on `main`** (Settings → Branches → Branch protection rules):

- Require status checks to pass before merging: all CI jobs — `Lint & Format
  Check`, `Type Check (mypy)`, `Test Python 3.15`, `Dependency Audit`,
  `Docker Image (build + smoke test)`, `All Checks Passed`.
- Require pull requests to be up to date before merging, and disallow force
  pushes / deletions on `main`.

With that rule in place, a PR can only be merged when lint, format, mypy, the
test suite, the dependency audit, and the image smoke test all pass — and the
merge itself (push to `main`) is what triggers the release pipeline.

## The flow: commit to release

```
develop ──commit──▶ tag vX.Y.Z ──▶ PR develop → main ──▶ merge ──▶ push to main ──▶ release pipeline ──▶ GHCR image
```

### 1. Commit and push to `develop`, then tag the release

Day-to-day work lands on `develop` (pushes there do NOT run CI — validation
happens on the PR to `main`). Dependabot's update PRs (Python deps via
`uv.lock`, Dockerfile base image) also target `develop` — see
`.github/dependabot.yml`.

```bash
# commit your work to develop and push it
git checkout develop && git pull
git add -A && git commit -m "feat: …"
git push origin develop

# when release-ready: bump the version with uv (updates pyproject.toml and
# re-locks uv.lock), commit that, tag the release, and push branch + tag
# together — the tag must match the version (the release pipeline re-checks
# this when the PR merges to main). Capture the version once and reuse it
# for the commit message and tag:
$UV_version=$(uv version --bump patch --short)
git commit -m "chore: bump version to $($UV_version)"
git tag "v$($UV_version)"
git push origin develop "v$($UV_version)"
```

### 2. Open the PR to `main`, merge it to publish

The PR runs the CI pipeline (lint + format, mypy, tests on Python 3.15,
`pip-audit`, Docker build + smoke test: non-root user, all tools register, HTTP
answers an MCP `initialize`). Branch protection on `main` requires all of these
to pass before merging. Superseded PR runs are cancelled; the merge itself is
never interrupted.

```bash
# generate the pull request develop -> main (or via the GitHub UI)
gh pr create --base main --head develop --title "Release v0.2.0" --body "…"

# merge it — the merge pushes to main, triggering release.yml, which builds
# amd64+arm64 and publishes the image to ghcr.io/<owner>/booklore-mcp
gh pr merge --merge    # then watch the "Release" workflow on the main branch
```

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
