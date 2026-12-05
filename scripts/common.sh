# Shared, project-scoped settings for KubeAgent scripts. Source, do not execute.
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CLUSTER_NAME="kubeagent"
KCTX="kind-${CLUSTER_NAME}"
NODE_IMAGE="${NODE_IMAGE:-kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5}"
GVISOR_VERSION="${GVISOR_VERSION:-20261130.0}"
GVISOR_BUNDLE="${REPO_ROOT}/.local/gvisor/${GVISOR_VERSION}/bundle"
STORAGE_DIR="${KUBEAGENT_STORAGE_DIR:-${REPO_ROOT}/.local/storage}"
SECRETS_DIR="${REPO_ROOT}/.local/secrets"
PG_HOST_PORT="${KUBEAGENT_PG_HOST_PORT:-15432}"
S3_HOST_PORT="${KUBEAGENT_S3_HOST_PORT:-19000}"
SANDBOX_IMAGE="${SANDBOX_IMAGE:-kubeagent-sandbox:0.1.0}"

kctl() { kubectl --context "${KCTX}" "$@"; }

require_project_context() {
  if ! kind get clusters 2>/dev/null | grep -qx "${CLUSTER_NAME}"; then
    echo "kind cluster '${CLUSTER_NAME}' does not exist" >&2
    return 1
  fi
  kubectl config get-contexts -o name | grep -qx "${KCTX}" || {
    echo "kube context ${KCTX} missing" >&2
    return 1
  }
}
