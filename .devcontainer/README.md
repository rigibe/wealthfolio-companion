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
