#!/usr/bin/env bash
# Rolling deployment for the member-space platform.
#
#   ./ops/deploy/deploy.sh --env test --image-tag 2026.12.05-1
#   ./ops/deploy/deploy.sh --env prod --image-tag 2026.12.05-1 --approved-by "$GITHUB_ACTOR"
#
# Steps: pre-flight (image tag in registry, environment healthy, deploy lock) ->
#        state file -> manual backup + alembic upgrade head on one node ->
#        rolling rollout (detach, drain, pull/up, health streak, attach) ->
#        smoke test -> notification.  Any failure after a container was replaced
#        triggers the rollback path.
#
# Secrets: this script and the repository never hold a private key.  Node commands
# run through a bastion (ssh with agent credentials, DEPLOY_SSH_BASTION) or the
# cloud assistant (DEPLOY_CLOUD_CLI + instance ids); registry and notification
# credentials come from the environment / CI secret store only.
set -euo pipefail

DEPLOY_DIR="${DEPLOY_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
export DEPLOY_DIR
export PYTHONPATH="${DEPLOY_DIR}/lib${PYTHONPATH:+:${PYTHONPATH}}"

PYTHON="${PYTHON:-python3}"
if ! command -v "${PYTHON}" >/dev/null 2>&1; then
  PYTHON=python
fi

log() { printf '%s deploy.sh: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; }

for required in DEPLOY_IMAGE_REPO DEPLOY_REDIS_URL DEPLOY_TRANSPORT; do
  if [ -z "${!required:-}" ]; then
    log "missing required environment variable ${required}"
    exit 2
  fi
done

if [ "${DEPLOY_TRANSPORT}" = "ssh" ] && [ -z "${DEPLOY_SSH_BASTION:-}" ]; then
  log "DEPLOY_TRANSPORT=ssh requires DEPLOY_SSH_BASTION"
  exit 2
fi

log "env=${DEPLOY_ENV:-<cli>} python=${PYTHON} dir=${DEPLOY_DIR}"
set +e
"${PYTHON}" -m deploylib.cli "$@"
code=$?
set -e

case "${code}" in
  0) log "deployment succeeded" ;;
  2) log "deployment refused by pre-flight (configuration)" ;;
  3) log "deployment refused: another deployment holds the lock" ;;
  *) log "deployment failed (exit ${code}); check the rollback section of the log" ;;
esac
exit "${code}"
