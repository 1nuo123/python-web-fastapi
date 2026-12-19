#!/usr/bin/env bash
set -euo pipefail

# Backward-compatible deployment wrapper.
# All container orchestration, Digest resolution, Caddy reload detection,
# full-stack readiness verification, and release ledger recording live in
# deploy/production.sh to eliminate split-brain script duplication.

BACKEND_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEPLOY_ROOT="$(dirname "$BACKEND_ROOT")"
FRONTEND_ROOT="${1:-${PRODUCTION_FRONTEND_ROOT:-$DEPLOY_ROOT/typescript-web-nuxt}}"

export PRODUCTION_FRONTEND_ROOT="$FRONTEND_ROOT"
exec bash "$BACKEND_ROOT/deploy/production.sh" deploy
