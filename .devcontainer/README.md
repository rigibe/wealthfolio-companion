# Development container

Open the repository in a Dev Containers-compatible editor and choose **Reopen in Container**. Start Docker first.
The container uses Python 3.13 on Debian, the same pinned base image as the production Dockerfile. Runtime and
development dependencies come from the hash-locked requirements files; Chromium is installed for browser tests.
The project is installed in editable mode when the container is created. The environment is separate from the
host's `.venv` and does not use or modify production data.

Run the CI checks in the container terminal:

```bash
ruff check src tests
mypy src
pytest -q --cov=brokersync --cov-report=term:skip-covered --cov-fail-under=90
```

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
  ruff check src tests &&
  mypy src &&
  pytest -q --cov=brokersync --cov-report=term:skip-covered --cov-fail-under=90
'
```

The mounted workspace must be writable by the image's `developer` user (UID 1000). The editable install runs in
the disposable container; test caches and other generated files can be written to the mounted workspace.
