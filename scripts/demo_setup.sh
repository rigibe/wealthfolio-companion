#!/usr/bin/env bash
# Prepare the isolated ETF demo (#37): scripts/demo_setup.sh [demo-dir] [companion-version]
# Writes into <demo-dir> (default: deploy/demo): companion.key (kept if it exists), .env (600) with a
# fresh WF_SECRET_KEY if missing, COMPANION_IMAGE resolved by pull-verified-image.sh (cosign-verified
# digest of the given - or latest released - version) and the argon2id hash of the public demo
# Wealthfolio password. Nothing is started and no production file is touched; existing .env values
# other than COMPANION_IMAGE are preserved.
# For a locally built image set COMPANION_IMAGE instead of a version - digest-pinned only, a mutable
# tag is refused (demo_smoke.sh is the one exception: it writes its own .env image line for the
# locally built CI image and passes DEMO_SETUP_SKIP_IMAGE=1):
#   COMPANION_IMAGE=companion:ci@sha256:<digest> scripts/demo_setup.sh <demo-dir>
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# Public demo-only passwords (docs/DEMO.md; keep the Wealthfolio one in step with demo.py - a test
# checks it). The Companion UI password is set by demo-init, never by this script.
WF_DEMO_PASSWORD='Wealthfolio-Demo-18088!'

die() { echo "demo_setup: $*" >&2; exit 1; }

[ $# -le 2 ] || die "usage: $0 [demo-dir] [companion-version]"
DEMO_DIR="${1:-$ROOT/deploy/demo}"
mkdir -p "$DEMO_DIR"
[ -f "$DEMO_DIR/docker-compose.yml" ] || cp "$ROOT/deploy/demo/docker-compose.yml" "$DEMO_DIR/"

KEY_FILE="$DEMO_DIR/companion.key"
if [ ! -f "$KEY_FILE" ]; then
  # 600 from the first byte (umask subshell): the key never exists world-readable, not even briefly.
  (umask 077; openssl rand -base64 32 >"$KEY_FILE")
  chmod 600 "$KEY_FILE"
  if chown 10001:10001 "$KEY_FILE" 2>/dev/null; then
    :
  elif command -v sudo >/dev/null 2>&1 && sudo -n chown 10001:10001 "$KEY_FILE" 2>/dev/null; then
    :
  else  # fail loudly rather than loosen the mode: production demands 600 owned by 10001
    die "could not chown $KEY_FILE to 10001:10001 (its mode stays 600, never loosened) - run: sudo chown 10001:10001 $KEY_FILE, then re-run $0"
  fi
  echo "demo_setup: companion.key created (keep it - without it the demo data cannot be opened)"
elif [ "$(stat -c '%a' "$KEY_FILE" 2>/dev/null)" != "600" ]; then
  chmod 600 "$KEY_FILE"  # a kept key is tightened to 600 - never loosened, never replaced
fi

ENV_FILE="$DEMO_DIR/.env"
(umask 077; touch "$ENV_FILE")
chmod 600 "$ENV_FILE"
if ! grep -q '^WF_SECRET_KEY=' "$ENV_FILE"; then
  printf 'WF_SECRET_KEY=%s\n' "$(openssl rand -base64 32)" >>"$ENV_FILE"
fi

if [ -n "${COMPANION_IMAGE:-}" ]; then
  # The scripted path only ever writes a digest-pinned image (the compose ${COMPANION_IMAGE:?}
  # claim); a mutable tag from the environment is refused, never written verbatim.
  if ! [[ "$COMPANION_IMAGE" =~ @sha256:[0-9a-f]{64}$ ]]; then
    die "COMPANION_IMAGE must be digest-pinned (name@sha256:<digest>); mutable tag '$COMPANION_IMAGE' refused - pass a version instead (its verified digest is resolved for you) or pin the image by digest"
  fi
  tmp="$(mktemp "$(dirname -- "$ENV_FILE")/.companion-env.XXXXXX")" || die "can't write next to $ENV_FILE"
  { grep -v '^COMPANION_IMAGE=' "$ENV_FILE" || true; echo "COMPANION_IMAGE=$COMPANION_IMAGE"; } >"$tmp"
  chmod 600 "$tmp"
  mv -f -- "$tmp" "$ENV_FILE"
  echo "demo_setup: COMPANION_IMAGE from the environment written to $ENV_FILE"
elif [ -n "${DEMO_SETUP_SKIP_IMAGE:-}" ]; then
  # demo_smoke.sh only: it wrote COMPANION_IMAGE (the locally built CI image) into .env itself.
  echo "demo_setup: image resolution skipped (COMPANION_IMAGE already in $ENV_FILE)"
else
  VERSION="${2:-}"
  if [ -z "$VERSION" ]; then
    latest="$(curl -fsSL -o /dev/null -w '%{url_effective}' https://github.com/rigibe/wealthfolio-companion/releases/latest)" \
      || die "can't resolve the latest companion release - pass a version: $0 $DEMO_DIR <version>"
    VERSION="${latest##*/v}"
  fi
  "$ROOT/scripts/pull-verified-image.sh" --env "$ENV_FILE" "$VERSION"
fi
chmod 600 "$ENV_FILE"
IMAGE="$(grep '^COMPANION_IMAGE=' "$ENV_FILE" | tail -n 1 | cut -d= -f2-)"
[ -n "$IMAGE" ] || die "no COMPANION_IMAGE in $ENV_FILE"

if ! grep -q '^WF_AUTH_PASSWORD_HASH=' "$ENV_FILE"; then
  command -v docker >/dev/null || die "docker is missing - needed to hash the demo Wealthfolio password"
  docker image inspect "$IMAGE" >/dev/null 2>&1 || docker pull "$IMAGE"
  WF_HASH="$(docker run --rm --entrypoint python3 "$IMAGE" -c \
    'import sys; from brokersync.vault import hash_password; sys.stdout.write(hash_password(sys.argv[1]))' \
    "$WF_DEMO_PASSWORD")" || die "hashing the demo Wealthfolio password with $IMAGE failed"
  if [ "${WF_HASH#\$argon2id\$}" = "$WF_HASH" ]; then
    die "the demo image produced no argon2id hash"
  fi
  printf "WF_AUTH_PASSWORD_HASH='%s'\n" "$WF_HASH" >>"$ENV_FILE"
  chmod 600 "$ENV_FILE"
fi

echo "demo_setup: $ENV_FILE is ready (600)"
echo "demo_setup: start it with: cd $DEMO_DIR && docker compose up -d"
echo "demo_setup: Companion https://127.0.0.1:18443 (password: Companion-Demo-18443!)"
echo "demo_setup: Wealthfolio http://127.0.0.1:18088 (password: $WF_DEMO_PASSWORD) - both public demo passwords"
