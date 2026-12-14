# Development container

Open the repository in a Dev Containers-compatible editor and choose **Reopen in Container**. Start Docker first.
The container uses Python 3.13 on Debian, the same pinned base image as the production Dockerfile. Runtime and
development dependencies come from the hash-locked requirements files; Chromium is installed for browser tests.
The project is installed in editable mode when the container is created. The environment is separate from the
host's `.venv` and does not use or modify production data.

Run the CI checks in the container terminal:

```bash
./scripts/check.sh
```

`scripts/check.sh` mirrors CI's test and scripts jobs: `ruff check src tests`, `mypy src`,
`pytest -q --cov=brokersync --cov-report=term:skip-covered --cov-fail-under=90`, and `shellcheck scripts/*.sh`
when shellcheck is installed.

## Container smoke tests

`.devcontainer/devcontainer.json` includes Docker-in-Docker
(`ghcr.io/devcontainers/features/docker-in-docker:2`), so the container smokes run inside this container:

```bash
docker build -t companion:ci .
scripts/docker_smoke.sh companion:ci
scripts/demo_smoke.sh companion:ci
```

or equivalently `./scripts/check.sh --smoke`, which builds `companion:ci` and runs both smokes like CI's docker
job. The devcontainer must run privileged for Docker-in-Docker - that is its prerequisite; without it there is no
inner Docker daemon. The smokes bind their published ports on loopback and reach them at `127.0.0.1` by default;
set `SMOKE_HOST` when the published ports are reached under another host name or address.

In restricted environments without Docker-in-Docker (for example an unprivileged container) the container smokes
are CI-only: rely on CI's docker job there instead of stubbing them locally.

Rebuild the container after changing either requirements file. The base image and Python dependencies are pinned;
Debian system packages and the Playwright browser download are obtained at build time and may change or require
network access. The production Docker image and its configuration are unchanged.

## Without an editor

From the repository root, build the image and run the checks with the workspace mounted:

```bash
docker build -f .devcontainer/Dockerfile -t wealthfolio-companion-dev:local .
docker run --rm -v "$PWD:/workspace" -w /workspace wealthfolio-companion-dev:local bash -c '
  pip install --no-deps --no-build-isolation -e . &&
  pip check &&
  ./scripts/check.sh
'
```

This plain image has no Docker-in-Docker, so the container smokes are CI-only on this path; use an editor
devcontainer (privileged, with Docker-in-Docker) or CI for them.

The mounted workspace must be writable by the image's `developer` user (UID 1000). The editable install runs in
the disposable container; test caches and other generated files can be written to the mounted workspace.
