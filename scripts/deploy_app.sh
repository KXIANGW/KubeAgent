#!/usr/bin/env bash
# Deploy the trusted roles (api, coordinator, brain) into kubeagent-system.
#   scripts/deploy_app.sh <image>            e.g. kubeagent-app:35ccf3c
# Overrides (to run beside a host-mode demo without sharing its state):
#   APP_SANDBOX_NS (default from config), APP_POSTGRES_DB, APP_S3_BUCKET
# Per-role Secrets are created from the git-ignored .env through stdin (never argv).
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
require_project_context

IMAGE="${1:?usage: scripts/deploy_app.sh <image>}"
eval "$(kpy -m kubeagent.config shell --secrets --llm-keys)"
SANDBOX_NS="${APP_SANDBOX_NS:-${SANDBOX_NAMESPACE}}"
POSTGRES_DB_NAME="${APP_POSTGRES_DB:-${POSTGRES_DB}}"
BUCKET="${APP_S3_BUCKET:-${S3_BUCKET}}"
kctl get namespace "${SANDBOX_NS}" >/dev/null

secret() {  # name, then KEY=VALUE lines on stdin
  kctl -n kubeagent-system create secret generic "$1" --from-env-file=/dev/stdin \
    --dry-run=client -o yaml | kctl apply -f - >/dev/null
}
printf 'KUBEAGENT_POSTGRES_PASSWORD=%s\n' "${POSTGRES_PASSWORD}" | secret kubeagent-db
printf 'KUBEAGENT_S3_ACCESS_KEY=%s\nKUBEAGENT_S3_SECRET_KEY=%s\n' \
  "${S3_ACCESS_KEY}" "${S3_SECRET_KEY}" | secret kubeagent-s3
if [[ -z "${GOOGLE_API_KEY:-}${ANTHROPIC_API_KEY:-}" ]]; then
  echo "warning: no LLM API key exported; live (non-trace) tasks will fail" >&2
fi
printf 'KUBEAGENT_GOOGLE_API_KEY=%s\nKUBEAGENT_ANTHROPIC_API_KEY=%s\n' \
  "${GOOGLE_API_KEY:-}" "${ANTHROPIC_API_KEY:-}" | secret kubeagent-llm
unset POSTGRES_PASSWORD S3_ACCESS_KEY S3_SECRET_KEY GOOGLE_API_KEY ANTHROPIC_API_KEY

sed -e "s|@IMAGE@|${IMAGE}|g" -e "s|@SANDBOX_NS@|${SANDBOX_NS}|g" \
    -e "s|@POSTGRES_DB@|${POSTGRES_DB_NAME}|g" -e "s|@S3_BUCKET@|${BUCKET}|g" \
    "${REPO_ROOT}/deploy/kubernetes/app.tmpl.yaml" | kctl apply -f -
for d in kubeagent-coordinator kubeagent-brain kubeagent-api; do
  kctl -n kubeagent-system rollout status "deploy/${d}" --timeout=180s
done
echo "UI: kubectl --context ${KCTX} -n kubeagent-system port-forward svc/kubeagent-api 8001:8000"
