#!/usr/bin/env bash
# Startup-level smoke test of the isolated ETF demo (#37), as CI runs it in the docker job:
#   scripts/demo_smoke.sh [companion-image]        # default: companion:ci (CI builds it first)
# Fresh demo project in a temp dir (never the repo, never a real demo): demo-init seeds it, both
# applications accept their documented demo passwords, the running Companion lists the demo accounts
# read live from Wealthfolio, the depot holds exactly the seven fabricated ETF positions and 25
# activities, a restart + a repeated demo-init change nothing, every published port is loopback-only -
# then the smoke project (and only it) is removed with down -v.
# Issuer look-through is deliberately not asserted: it needs the live network and is not a startup
# prerequisite of the demo.
# SMOKE_HOST overrides where curl reaches the published ports (default 127.0.0.1; the binds stay loopback).
set -euo pipefail

IMAGE="${1:-companion:ci}"
SMOKE_HOST="${SMOKE_HOST:-127.0.0.1}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d)"
PROJECT="wealthfolio-companion-demo-smoke-$$"
DEMO_DIR="$WORK/demo"
mkdir -p "$DEMO_DIR"
cp "$ROOT/deploy/demo/docker-compose.yml" "$DEMO_DIR/"

compose() { docker compose -p "$PROJECT" --project-directory "$DEMO_DIR" -f "$DEMO_DIR/docker-compose.yml" "$@"; }
cleanup() {
  compose down -v >/dev/null 2>&1 || true
  rm -rf "$WORK" 2>/dev/null || sudo -n rm -rf "$WORK" >/dev/null 2>&1 || true
}
trap cleanup EXIT

# Single source for the demo constants (S3): passwords and the seven ISINs are read out of demo.py,
# never re-typed here - a changed constant there fails this extraction loudly instead of drifting.
WF_PASSWORD="$(sed -n 's/^WF_PASSWORD = "\([^"]*\)".*/\1/p' "$ROOT/src/brokersync/demo.py")"
UI_PASSWORD="$(sed -n 's/^UI_PASSWORD = "\([^"]*\)".*/\1/p' "$ROOT/src/brokersync/demo.py")"
ISIN_LIST="$(grep -oE '[A-Z]{2}[A-Z0-9]{9}[0-9]' "$ROOT/src/brokersync/demo.py" | sort -u)"
EXPECTED_ISINS="$(printf '%s' "$ISIN_LIST" | paste -sd, -)"
if [ -z "$WF_PASSWORD" ] || [ -z "$UI_PASSWORD" ]; then
  echo "demo smoke: could not read the demo passwords from demo.py" >&2; exit 1
fi
if [ "$(printf '%s\n' "$ISIN_LIST" | wc -l)" -ne 7 ]; then
  echo "demo smoke: expected the seven demo ISINs in demo.py, got: $EXPECTED_ISINS" >&2; exit 1
fi

# The smoke image is the locally built CI image: this script writes its own .env image line and
# demo_setup.sh (which refuses mutable COMPANION_IMAGE tags on the scripted user path) only fills
# in key, secret and password hash around it.
(umask 077; printf 'COMPANION_IMAGE=%s\n' "$IMAGE" >"$DEMO_DIR/.env")
COMPANION_IMAGE='' DEMO_SETUP_SKIP_IMAGE=1 "$ROOT/scripts/demo_setup.sh" "$DEMO_DIR" >/dev/null
compose up -d

fail() { echo "demo smoke: $*" >&2; compose logs --tail=80 >&2 || true; exit 1; }

wf_login() {  # prints the wf_session token; empty while Wealthfolio is not up yet
  local headers="$WORK/wf-headers" token
  curl -s -D "$headers" -o /dev/null -H 'content-type: application/json' \
    -d "{\"password\":\"$WF_PASSWORD\"}" "http://$SMOKE_HOST:18088/api/v1/auth/login" || true
  token="$(sed -n 's/^[Ss]et-[Cc]ookie: wf_session=\([^;]*\).*/\1/p' "$headers" 2>/dev/null | tr -d '\r' | tail -n 1 || true)"
  printf '%s' "$token"
}

# One readiness wait for every 'is it up yet' loop (Wealthfolio login, Companion health,
# again after the restart): retry the command 90 times, 2 s apart.
wait_for() {  # wait_for <command...>
  local _try
  for _try in $(seq 1 90); do
    "$@" >/dev/null 2>&1 && return 0
    sleep 2
  done
  "$@" >/dev/null 2>&1
}

TOKEN=""
wf_ready() { TOKEN="$(wf_login)"; [ -n "$TOKEN" ]; }

wait_for wf_ready || fail "Wealthfolio did not accept the demo password"
wait_for curl -fsk -o /dev/null "https://$SMOKE_HOST:18443/healthz" || fail "Companion UI did not come up"

# Companion login with the demo UI password (the normal /login, no setup code involved).
curl -sk -c "$WORK/cookies" -o /dev/null "https://$SMOKE_HOST:18443/login"
curl -sk -b "$WORK/cookies" -c "$WORK/cookies" -o /dev/null -w '%{http_code}' \
  --data-urlencode "password=$UI_PASSWORD" "https://$SMOKE_HOST:18443/login" >"$WORK/login-code"
grep -qx '303' "$WORK/login-code" || fail "Companion rejected the demo UI password"
curl -sk -b "$WORK/cookies" -o /dev/null -w '%{http_code} %{redirect_url}' "https://$SMOKE_HOST:18443/" >"$WORK/home"
grep -q '^200' "$WORK/home" || fail "Companion home is not reachable after the demo login"

# P2: the running Companion itself reaches Wealthfolio through its configured address and stored
# password - the broker page lists Wealthfolio's accounts from a live read (wf_accounts); with a
# wrong address or a stale password the account options would be empty.
curl -sk -b "$WORK/cookies" -o "$WORK/brokers-page" "https://$SMOKE_HOST:18443/brokers/dkb" \
  || fail "Companion broker page is not reachable"
if ! grep -q 'Demo Cash' "$WORK/brokers-page" || ! grep -q 'Demo Depot' "$WORK/brokers-page"; then
  fail "Companion did not list the demo accounts read from Wealthfolio (configured address/password)"
fi

check_port() {
  local bound
  bound="$(compose port "$1" "$2")"
  case "$bound" in
    127.0.0.1:*) ;;
    *) fail "$1:$2 is published on $bound, not loopback only" ;;
  esac
}
check_port companion 8443
check_port companion 8090
check_port wealthfolio 8088

check_demo() {  # $1: WF token; prints "<activities> <positions>"
  TOKEN="$1" EXPECTED_ISINS="$EXPECTED_ISINS" SMOKE_HOST="$SMOKE_HOST" python3 - <<'PY'
import json, os, time, urllib.error, urllib.request

base = f"http://{os.environ.get('SMOKE_HOST', '127.0.0.1')}:18088/api/v1"
token = os.environ["TOKEN"]

def call(method, path, body=None):
    req = urllib.request.Request(base + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {token}",
                                          "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)

def depot_holdings(depot_id):
    # Wealthfolio 3.13.1 calculates holdings in the background after activities are booked
    # (asset enrichment first, then the portfolio job): until then GET /holdings answers
    # 503 HOLDINGS_PENDING ("Holdings are updating. Try again in a moment.") - the same
    # background recalculation Companion's _check_holdings waits out with recalc_wait.
    # Only that 503 is retried (90 x 2 s, like wait_for); every other error fails at once.
    for attempt in range(90):
        try:
            return call("GET", f"/holdings?accountId={depot_id}")
        except urllib.error.HTTPError as e:
            if e.code != 503 or attempt == 89:
                raise
            time.sleep(2)

accounts = {a["name"]: a for a in call("GET", "/accounts")}
assert accounts["Demo Cash"]["accountType"] == "CASH", accounts
depot = accounts["Demo Depot"]
assert depot["accountType"] == "SECURITIES" and depot["currency"] == "EUR", depot
search = call("POST", "/activities/search", {
    "page": 0, "pageSize": 500, "accountIdFilter": [accounts["Demo Cash"]["id"], depot["id"]],
    "dateFrom": "2024-01-01", "dateTo": "2024-12-31", "sort": {"id": "date", "desc": False}})
activities = search["data"]
assert all("[SYNC demo:" in a.get("comment", "") for a in activities), "foreign activity in the demo"
holdings = depot_holdings(depot['id'])
isins = {h["instrument"]["symbol"] for h in holdings if h["holdingType"] == "security"}
expected = set(os.environ["EXPECTED_ISINS"].split(","))  # the seven ISINs from demo.py (see above)
assert isins == expected, f"positions {sorted(isins)} != the seven demo ISINs"
print(f"{len(activities)} {len(isins)}")
PY
}

before="$(check_demo "$TOKEN")" || fail "the seeded demo does not hold 25 activities / 7 positions"
[ "$before" = "25 7" ] || fail "expected '25 7' (activities, positions), got '$before'"

compose restart companion wealthfolio >/dev/null
TOKEN=""
wait_for wf_ready || fail "Wealthfolio did not accept the demo password after the restart"
wait_for curl -fsk -o /dev/null "https://$SMOKE_HOST:18443/healthz" \
  || fail "Companion UI did not come back after the restart"
compose run --rm demo-init >/dev/null || fail "a repeated demo-init failed"
after="$(check_demo "$TOKEN")" || fail "the demo changed across the restart"
[ "$after" = "$before" ] || fail "restart changed the demo: '$before' -> '$after'"

echo "demo smoke test passed ($before activities/positions, loopback only)"
