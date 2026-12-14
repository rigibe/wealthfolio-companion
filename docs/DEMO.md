# Demo: try Companion with seven sample ETFs

The demo starts Wealthfolio and Companion together on your own machine, already connected, with
documented demo passwords and a fabricated portfolio of seven ETFs — no broker account, no bank
login, no interactive first-password setup, and no contact with any production installation.
It exists so you can explore the interface and the ETF look-through (X-Ray) before committing to
a real setup.

Everything in it is invented: accounts, quantities, prices and dates are fabricated, the ETFs
overlap deliberately to show provider and replication differences, and nothing in the demo is an
investment recommendation or advice.

## Prerequisites

- Docker with Compose v2 (`docker compose`)
- `cosign` 3 or newer — the demo Companion image is resolved and verified exactly like production
  (see [Verified image](../README.md#verified-image-docker-podman-unraid))
- `openssl` and `curl` (for the setup script)

The first start downloads the images; opening X-Ray later fetches issuer holdings lists over the
network (see [What leaves your machine](#what-leaves-your-machine)).

## Start

From a checkout of this repository:

```bash
./scripts/demo_setup.sh            # or: ./scripts/demo_setup.sh deploy/demo <version>
cd deploy/demo
docker compose up -d
docker compose logs demo-init      # one-shot seeding of the fabricated portfolio
```

`demo_setup.sh` writes only into the demo folder: `companion.key` (generated once at mode 600,
kept if it already exists — a kept key is tightened to 600, never loosened; if it cannot be given
to the container user it fails loudly instead) and `.env` (mode 600) with a fresh Wealthfolio secret key, the hash of the demo
Wealthfolio password, and `COMPANION_IMAGE` — the cosign-verified digest of the latest released
Companion version, or of `<version>` if you name one. Re-running it preserves your secret key.

Then open:

| Application | Address | Password (public, demo only) |
|---|---|---|
| Companion | https://127.0.0.1:18443 (http://127.0.0.1:18090 redirects there) | `Companion-Demo-18443!` |
| Wealthfolio | http://localhost:18088 | `Wealthfolio-Demo-18088!` |

Both passwords are known to everyone by design (they are printed here and in this repository).
Leave the port bindings on loopback (the default) — see [Security notes](#security-notes).

## What is seeded

Two EUR accounts — **Demo Cash** (cash) and **Demo Depot** (securities) — and 25 activities,
booked through Wealthfolio's own API under stable `[SYNC demo:<id>]` references: one deposit
covering all buys, seven buys, and one dividend of the distributing SPDR ETF. No broker is
configured and no real credential exists in the demo.

| ISIN | Seeded name | Why it is there |
|---|---|---|
| IE00B6YX5C33 | SPDR S&P 500 UCITS ETF (Dist) | SPDR; physical; distributing (the seeded dividend) |
| IE00B3YCGJ38 | Invesco S&P 500 UCITS ETF Acc | Invesco; synthetic — X-Ray prefers its index list |
| IE00BMTX1Y45 | iShares S&P 500 Swap UCITS ETF | iShares; synthetic swap basket, labelled as such |
| IE00BDBRDM35 | iShares Core Global Aggregate Bond EUR Hedged UCITS ETF | iShares; EUR-hedged bond ETF (see the hedge limitation below) |
| IE00BJ0KDQ92 | Xtrackers MSCI World UCITS ETF 1C | Xtrackers; physical |
| IE000BI8OT95 | Amundi Core MSCI World UCITS ETF | Amundi; its lists are always marked as fund holdings (basket caution) |
| IE00BK5BQT80 | Vanguard FTSE All-World UCITS ETF Acc | Vanguard; physical |

These are the share classes of the issuers Companion fetches automatically; no manual-upload
issuer is included. Look-through behaves exactly as in a real installation:

- **Missing lists are reported, not hidden.** Provider lists can be unavailable or rejected;
  X-Ray then shows the reason per ETF. Issuer availability is never a startup prerequisite —
  the demo works offline, it just cannot complete an exposure analysis without lists.
- **Synthetic lists are labelled.** The iShares swap list is a collateral basket, not the index;
  Amundi lists carry the fund-holdings caution. Companion never presents either as index exposure.
- **EUR hedging does not change the currency classification.** The bond ETF still counts as
  foreign currency in Companion's analysis, hedged or not — see
  [Known limitations](FEATURES.md#known-limitations).

## Persistence, restarts, and interrupted starts

Demo data lives in the demo project's own volumes
(`wealthfolio-companion-demo_companion-data`, `…_companion-tls`, `…_wealthfolio-data` — list them
with `docker volume ls`). Restarting or recreating the containers keeps everything.

Every `docker compose up` first runs the one-shot `demo-init` service. It verifies that all demo
activities are present and creates nothing on a healthy demo. First seeding also sets Wealthfolio's
base currency to EUR (a fresh Wealthfolio has none, and without one it cannot calculate holdings);
a completed demo's base currency is left alone. If a start was interrupted while
seeding, the next start simply finishes the seeding — nothing is duplicated. If you delete a demo
activity (or its account) in Wealthfolio after the demo completed, `demo-init` fails loudly and
recreates **nothing**: a deletion may be your decision. To start over, reset the demo as below.

## Stop, and remove only the demo data

```bash
cd deploy/demo
docker compose down        # stops the demo, keeps its data
```

Removing the demo's data — and only the demo's — is a separate, explicit step:

```bash
docker compose -p wealthfolio-companion-demo down -v   # deletes the demo project's volumes
rm companion.key .env                                  # generated files in this folder (git-ignored)
```

Check first with `docker compose ls` and `docker volume ls | grep wealthfolio-companion-demo`
that the project named there is the demo project. The `-v` targets the demo project only; it
cannot touch a production installation, which uses different project names, ports and volumes.
You can also simply delete the whole checkout once the containers are down.

## Security notes

- **Loopback only by default.** All published ports are bound to `127.0.0.1`, so the public demo
  passwords are reachable only from this machine. Do not rebind them to `0.0.0.0` or publish them
  through a reverse proxy — anyone who can reach the ports can sign in as the demo user.
- **Isolation.** The demo has its own Compose project, ports (18443/18090/18088), volumes, secret
  key and credentials. It never reads or writes a production installation's data.
- **No production defaults.** `demo-init` runs only with `COMPANION_DEMO=1`, which exists only in
  `deploy/demo/docker-compose.yml` (the one-shot `demo-init` service — the long-running Companion
  needs no flag); it sets a password only where none exists yet and refuses a data folder whose
  saved Wealthfolio address is not the demo's. Which passwords are preserved differs by app: a
  **Companion UI** password you chose inside the demo is preserved. A **Wealthfolio** password you
  changed inside Wealthfolio itself is *not* silently preserved or re-synced — Companion cannot
  know a password that was changed behind its back: `demo-init` then fails with a message naming
  the remedy (enter the new password in Companion's settings, or reset the demo), instead of
  blocking every later start without saying why. The normal first-password setup code flow is
  unchanged outside the demo.
- **Hardening as production.** The Companion and demo-init containers run read-only with all
  capabilities dropped and `no-new-privileges`; the Companion image is the same cosign-verified
  digest as production, and Wealthfolio is pinned by version and digest (3.13.1; bumped
  deliberately, tag and digest together — Dependabot proposes, then `scripts/demo_smoke.sh` proves).
- **Docker access is the trust boundary**, as always: whoever can run Docker on this machine can
  read the demo's key and data. The demo holds only fabricated data, but keep the usual care.

## What leaves your machine

- Image pulls on setup/first start.
- When you open or refresh X-Ray, Companion fetches issuer holdings lists for the seven ISINs —
  only the ISIN leaves the container, only to the issuers' allow-listed hosts.
- Wealthfolio may fetch market quotes for the seeded ISINs from its configured providers.

No broker is contacted, and no credential other than the two published demo passwords exists.

## Updating the demo

```bash
./scripts/demo_setup.sh deploy/demo <new-version>   # verified Companion image digest, secrets kept
cd deploy/demo && docker compose pull && docker compose up -d
```

## Something does not start?

`docker compose -p wealthfolio-companion-demo logs demo-init` shows seeding problems (a missing
activity after you deleted one is the loud failure described above). If it says Wealthfolio rejected
the stored demo password, you changed the Wealthfolio password inside Wealthfolio: set the new one
in Companion's settings (Wealthfolio password), or reset the demo as above. Port clashes on
18443/18090/18088 mean another service uses them; change the host side of the mapping in
`deploy/demo/docker-compose.yml` together with Wealthfolio's CORS origin
(`http://localhost:<host-port>`).
