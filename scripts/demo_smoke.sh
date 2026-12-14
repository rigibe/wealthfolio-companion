#!/usr/bin/env bash
# Startup-level smoke test of the isolated ETF demo (#37), as CI runs it in the docker job:
#   scripts/demo_smoke.sh [companion-image]        # default: companion:ci (CI builds it first)
# Fresh demo project in a temp dir (never the repo, never a real demo): demo-init seeds it, both
# applications accept their documented demo passwords, the depot holds exactly the seven fabricated
# ETF positions and 25 activities, a restart + a repeated demo-init change nothing, every published
# port is loopback-only - then the smoke project (and only it) is removed with down -v.
# Issuer look-through is deliberately not asserted: it needs the live network and is not a startup
# prerequisite of the demo.
set -euo pipefail

IMAGE="${1:-companion:ci}"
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

COMPANION_IMAGE="$IMAGE" "$ROOT/scripts/demo_setup.sh" "$DEMO_DIR" >/dev/null
compose up -d

fail() { echo "demo smoke: $*" >&2; compose logs --tail=80 >&2 || true; exit 1; }

wf_login() {  # prints the wf_session token; empty while Wealthfolio is not up yet
  local headers="$WORK/wf-headers" token
  curl -s -D "$headers" -o /dev/null -H 'content-type: application/json' \
    -d '{"password":"Wealthfolio-Demo-18088!"}' http://127.0.0.1:18088/api/v1/auth/login || true
  token="$(sed -n 's/^[Ss]et-[Cc]ookie: wf_session=\([^;]*\).*/\1/p' "$headers" 2>/dev/null | tr -d '\r' | tail -n 1 || true)"
  printf '%s' "$token"
}

TOKEN=""
for _ in $(seq 1 90); do
  TOKEN="$(wf_login)"
  [ -n "$TOKEN" ] && break
  sleep 2
done
[ -n "$TOKEN" ] || fail "Wealthfolio did not accept the demo password"

for _ in $(seq 1 90); do
  curl -fsk -o /dev/null https://127.0.0.1:18443/healthz && break
  sleep 2
done
curl -fsk -o /dev/null https://127.0.0.1:18443/healthz || fail "Companion UI did not come up"

# Companion login with the demo UI password (the normal /login, no setup code involved).
curl -sk -c "$WORK/cookies" -o /dev/null https://127.0.0.1:18443/login
curl -sk -b "$WORK/cookies" -c "$WORK/cookies" -o /dev/null -w '%{http_code}' \
  --data-urlencode "password=Companion-Demo-18443!" https://127.0.0.1:18443/login >"$WORK/login-code"
grep -qx '303' "$WORK/login-code" || fail "Companion rejected the demo UI password"
curl -sk -b "$WORK/cookies" -o /dev/null -w '%{http_code} %{redirect_url}' https://127.0.0.1:18443/ >"$WORK/home"
grep -q '^200' "$WORK/home" || fail "Companion home is not reachable after the demo login"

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
  TOKEN="$1" python3 - <<'PY'
import json, os, urllib.request

base = "http://127.0.0.1:18088/api/v1"
token = os.environ["TOKEN"]

def call(method, path, body=None):
    req = urllib.request.Request(base + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {token}",
                                          "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)

accounts = {a["name"]: a for a in call("GET", "/accounts")}
assert accounts["Demo Cash"]["accountType"] == "CASH", accounts
depot = accounts["Demo Depot"]
assert depot["accountType"] == "SECURITIES" and depot["currency"] == "EUR", depot
search = call("POST", "/activities/search", {
    "page": 0, "pageSize": 500, "accountIdFilter": [accounts["Demo Cash"]["id"], depot["id"]],
    "dateFrom": "2024-01-01", "dateTo": "2024-12-31", "sort": {"id": "date", "desc": False}})
activities = search["data"]
assert all("[SYNC demo:" in a.get("comment", "") for a in activities), "foreign activity in the demo"
holdings = call("GET", f"/holdings?accountId={depot['id']}")
isins = {h["instrument"]["symbol"] for h in holdings if h["holdingType"] == "security"}
expected = {"IE00B6YX5C33", "IE00B3YCGJ38", "IE00BMTX1Y45", "IE00BDBRDM35",
            "IE00BJ0KDQ92", "IE000BI8OT95", "IE00BK5BQT80"}
assert isins == expected, f"positions {sorted(isins)} != the seven demo ISINs"
print(f"{len(activities)} {len(isins)}")
PY
}

before="$(check_demo "$TOKEN")" || fail "the seeded demo does not hold 25 activities / 7 positions"
[ "$before" = "25 7" ] || fail "expected '25 7' (activities, positions), got '$before'"

compose restart companion wealthfolio >/dev/null
TOKEN=""
for _ in $(seq 1 90); do
  TOKEN="$(wf_login)"
  [ -n "$TOKEN" ] && break
  sleep 2
done
[ -n "$TOKEN" ] || fail "Wealthfolio did not accept the demo password after the restart"
for _ in $(seq 1 90); do
  curl -fsk -o /dev/null https://127.0.0.1:18443/healthz && break
  sleep 2
done
curl -fsk -o /dev/null https://127.0.0.1:18443/healthz || fail "Companion UI did not come back after the restart"
compose run --rm demo-init >/dev/null || fail "a repeated demo-init failed"
after="$(check_demo "$TOKEN")" || fail "the demo changed across the restart"
[ "$after" = "$before" ] || fail "restart changed the demo: '$before' -> '$after'"

echo "demo smoke test passed ($before activities/positions, loopback only)"
