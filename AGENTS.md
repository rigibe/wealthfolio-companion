# Wealthfolio Companion

Read-only broker integrations fetch transactions and synchronize them, deduplicated, to a self-hosted Wealthfolio. The Python package is `brokersync`; the issue backlog is `rigibe/wealthfolio-companion`.

## Agent skills

### Issue tracker

Issues are tracked in GitHub at `rigibe/wealthfolio-companion`. See `docs/agents/issue-tracker.md`.

### Triage labels

Triage uses the five default labels. See `docs/agents/triage-labels.md`.

### Domain docs

This is a single-context repository. See `docs/agents/domain.md`.

## Essential safeguards

- Preserve existing transaction IDs, activity comments and `[SYNC <broker>:<id>]` references: they prevent duplicate bookings. Never recreate a missing activity without the user's approval. Mark a transaction synced only when all its activities exist.
- Broker adapters are read-only. Protect PIN/TAN lock-out guards and never retry authentication or challenges automatically. Unknown events must be reported, not silently booked or discarded.
- Keep secrets in the vault, never in logs, notifications or the repository. Use fabricated test data. Production data and keys must follow the existing encryption and crash-safe re-encryption paths.
- Preserve existing user data and assignments; do not overwrite or delete them as a side effect of synchronization. One broker's failure must not stop others.
- Add database changes through a new `state.MIGRATIONS` entry; define meta keys in `meta_keys.py`. Update configuration through the existing locked update path.
- Runtime dependencies are hash-locked: run `scripts/lock.sh` when dependency inputs change. Ruff complexity is at most 15; a new C901 exception requires an issue.

## Task-specific instructions

Before changing an area, read **every applicable** reference below; they contain the detailed invariants, not optional background. Update the relevant reference when its rules change.

- **Booking, matching, settlement, coverage, unknowns or reset:** [booking](docs/agent-reference/booking.md). For matching changes also update `contract/dedup/` and the addon's copy.
- **Broker adapters, login, sessions, rate limits or adding a bank:** [brokers](docs/agent-reference/brokers.md).
- **Encryption, credentials, authentication, TLS, backups, logs or hardening:** [security](docs/agent-reference/security.md).
- **Installation, dependencies, CI, containers, updates or releases:** [deployment](docs/agent-reference/deployment.md); see also [security operations](docs/SECURITY-OPERATIONS.md) and [operations](docs/OPERATIONS.md).
- **UI, forms, accessibility, navigation, appearance or translations:** [UI](docs/agent-reference/ui.md).
- **X-Ray, look-through, taxonomies, logos or service switches:** [services](docs/agent-reference/services.md); for addon computation or storage changes also follow [the X-Ray contract](contract/xray/README.md).
- **Database, configuration concurrency or time handling:** [state](docs/agent-reference/state.md).
- **Component locations and behavior:** [component reference](docs/agent-reference/layout.md) and [architecture](ARCHITECTURE.md). Check the implementation and tests for current behavior.

## Checks

Use the [devcontainer](.devcontainer/README.md) for checks when available; it has the locked dependencies described in `requirements.txt` and `requirements-dev.txt`. For code changes run `./scripts/check.sh` — it mirrors CI's gates (`ruff check src tests`, `mypy src`, the coverage form of `pytest -q` with `--cov-fail-under=90`, and `shellcheck scripts/*.sh` when installed), so a coverage drop fails locally too. Run the relevant tests during iteration as needed. For shell files outside `scripts/`, run `shellcheck` on them (CI's scripts job covers `ct/`, `install/` and `deploy/` too). See [deployment](docs/agent-reference/deployment.md) for CI, release and versioning requirements.

Container smokes run inside the devcontainer via Docker-in-Docker (`./scripts/check.sh --smoke` builds `companion:ci` and runs `scripts/docker_smoke.sh` + `scripts/demo_smoke.sh`, like CI's docker job); where Docker-in-Docker is unavailable (an unprivileged/restricted container) they are CI-only — say so rather than stubbing them.

- **Base check before pushing or opening a PR:** `git fetch`, then `git diff --stat origin/main...HEAD` must list only the files this change intends. Done when the diff is exactly that. If `main` has moved since branching, rebase (or cherry-pick) only this change's commits onto `origin/main` first — a branch started from another feature branch or a stale `main` otherwise carries unrelated commits into the PR. Resolve changelog conflicts by keeping released sections released and putting the new entry under a fresh `## Unreleased`.
- **Stale editable metadata:** `scripts/check_env.sh` checks the installed distribution against `pyproject.toml` (`--fix` reinstalls this worktree's metadata and clears a shadowing `src/*.egg-info`); run it before trusting a `test_version_is_the_same_everywhere` failure after a base switch. CI installs fresh and is unaffected.

Documentation and code are in English; UI text supports German and English. End-user documentation describes the current standalone product, not migration history.
