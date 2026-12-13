#!/usr/bin/env bash
# Editable-metadata preflight (retro #28): pytest imports this worktree's code via pythonpath=["src"],
# but importlib.metadata and the editable .pth read the one install shared by every worktree — after a
# version bump it lags pyproject.toml (test_version_is_the_same_everywhere fails spuriously), and after
# a worktree is deleted it points nowhere (subprocess `python -m brokersync...` finds no module).
#   scripts/check_env.sh          check only (exit 1 with the remedy when stale)
#   scripts/check_env.sh --fix    clear a shadowing src/*.egg-info and reinstall this worktree editable
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

expected="$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')"
installed="$(python3 -c 'from importlib.metadata import version; print(version("wealthfolio-companion"))' 2>/dev/null || echo none)"
# The editable install is shared by every worktree: its .pth may point at another (since deleted)
# worktree's src — version still matches, subprocesses (`python -m brokersync...`) then find nothing.
neutral="$(mktemp -d)"
trap 'rm -rf "$neutral"' EXIT
resolved="$(cd "$neutral" && python3 -c 'import brokersync, pathlib; print(pathlib.Path(brokersync.__file__).resolve())' 2>/dev/null || echo none)"
stale=""
[ "$expected" = "$installed" ] || stale="installed=$installed pyproject=$expected"
case "$resolved" in
  "$PWD"/src/*) ;;
  *) stale="${stale:+$stale; }editable import resolves to $resolved, not $PWD/src"
esac
if compgen -G "src/*.egg-info" >/dev/null; then
  stale="${stale:+$stale; }a src/*.egg-info shadows the metadata under pytest"
fi

if [ -z "$stale" ]; then
  echo "editable metadata matches pyproject.toml ($expected) and resolves into this worktree"
  exit 0
fi

echo "stale editable metadata: $stale" >&2
if [ "${1:-}" = "--fix" ]; then
  rm -rf src/*.egg-info
  pip install --no-deps --no-build-isolation -e .
  echo "reinstalled editable metadata from this worktree"
else
  echo "run scripts/check_env.sh --fix to reinstall this worktree's metadata (CI installs fresh, unaffected)" >&2
  exit 1
fi
