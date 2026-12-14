#!/usr/bin/env bash
# Local gates mirroring CI (.github/workflows/ci.yml): ruff, mypy and pytest with the 90% coverage
# floor from its test job, plus the shellcheck of its scripts job when shellcheck is installed.
#   scripts/check.sh           the gates above (no Docker needed)
#   scripts/check.sh --smoke   additionally build companion:ci and run scripts/docker_smoke.sh and
#                              scripts/demo_smoke.sh on it, like CI's docker job; when Docker is
#                              unavailable the smokes are skipped with a notice (CI-only then)
# If test_version_is_the_same_everywhere fails after a base switch, run scripts/check_env.sh --fix
# (stale editable metadata; CI installs fresh and is unaffected).
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

smoke=0
for arg in "$@"; do
  case "$arg" in
    --smoke) smoke=1 ;;
    -h | --help) echo "usage: $0 [--smoke]"; exit 0 ;;
    *) echo "check.sh: unknown argument '$arg' (usage: $0 [--smoke])" >&2; exit 2 ;;
  esac
done

ruff check src tests
mypy src
pytest -q --cov=brokersync --cov-report=term:skip-covered --cov-fail-under=90
if command -v shellcheck >/dev/null 2>&1; then
  shellcheck scripts/*.sh
else
  echo "check.sh: shellcheck not found - skipping 'shellcheck scripts/*.sh' (CI's scripts job runs it)"
fi

if [ "$smoke" = 1 ]; then
  if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
    echo "check.sh: docker is unavailable - skipping the container smokes (CI-only here; CI's docker job runs them)"
  else
    docker build -t companion:ci .
    scripts/docker_smoke.sh companion:ci
    scripts/demo_smoke.sh companion:ci
  fi
fi
