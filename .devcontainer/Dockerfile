FROM python:3.13-slim-trixie@sha256:2d44738ebf4ce5f63b9d9ea871e9c7cfdc0426f7b0c97cac915fd88ded1d86bb

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/playwright \
    VIRTUAL_ENV=/opt/companion-dev \
    PATH=/opt/companion-dev/bin:$PATH

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates gh shellcheck \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 1000 --shell /bin/bash developer \
    && python -m venv "$VIRTUAL_ENV"

COPY requirements.txt requirements-dev.txt /tmp/requirements/
RUN pip install --require-hashes --only-binary :all: -r /tmp/requirements/requirements.txt \
    && pip install --require-hashes --only-binary :all: -r /tmp/requirements/requirements-dev.txt \
    && python -m playwright install --with-deps chromium \
    && chmod -R a+rX /opt/playwright \
    && chown -R developer:developer "$VIRTUAL_ENV"

USER developer
