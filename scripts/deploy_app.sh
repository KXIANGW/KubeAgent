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
# The roles get Pod create/delete/exec in SANDBOX_NS: only a sandbox namespace set up like
# kubeagent-sandbox (Pod Security restricted, default-deny ingress and egress) qualifies.
case "${SANDBOX_NS}" in
  kube-*|default|kubeagent-system|kubeagent-storage|local-path-storage)
    echo "refusing sandbox namespace ${SANDBOX_NS}" >&2; exit 1 ;;
esac
if [[ "$(kctl get namespace "${SANDBOX_NS}" \
      -o jsonpath='{.metadata.labels.pod-security\.kubernetes\.io/enforce}')" != restricted ]]; then
  echo "namespace ${SANDBOX_NS} must enforce Pod Security 'restricted'" >&2; exit 1
fi
# A policy selecting every Pod, both directions, with no allow rules. A sanity check, not a
# proof of isolation (another policy could still allow traffic): that is what
# tests/integration/test_p6b_security.py verifies with real probes.
if ! kctl -n "${SANDBOX_NS}" get networkpolicy -o jsonpath='{range .items[*]}{.spec.podSelector}|{.spec.policyTypes}|{.spec.ingress}|{.spec.egress}{"\n"}{end}' \
    | grep -qxE '\{\}\|\["(Ingress","Egress|Egress","Ingress)"\]\|\|'; then
  echo "namespace ${SANDBOX_NS} needs a default-deny NetworkPolicy (Ingress and Egress)" >&2
  exit 1
fi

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
# Revoke what an earlier deployment granted and this one does not: the old Node ClusterRole,
# and the sandbox RoleBindings left in a previously used sandbox namespace.
kctl delete clusterrolebinding,clusterrole kubeagent-coordinator-nodes --ignore-not-found >/dev/null
kctl get rolebinding -A --no-headers -o custom-columns=NS:.metadata.namespace,NAME:.metadata.name |
  while read -r ns name; do
    if [[ "${ns}" != "${SANDBOX_NS}" ]] &&
       [[ "${name}" == kubeagent-coordinator-sandbox || "${name}" == kubeagent-brain-exec ]]; then
      kctl -n "${ns}" delete "rolebinding/${name}" "role/${name}" --ignore-not-found
    fi
  done
for d in kubeagent-coordinator kubeagent-brain kubeagent-api; do
  # Secrets are read at container start: restart so changed keys take effect.
  kctl -n kubeagent-system rollout restart "deploy/${d}" >/dev/null
  kctl -n kubeagent-system rollout status "deploy/${d}" --timeout=180s
done
echo "UI: kubectl --context ${KCTX} -n kubeagent-system port-forward svc/kubeagent-api 8001:8000"
