#!/usr/bin/env bash
# Create the project kind cluster (1 control-plane + 2 gVisor-capable workers).
# Only creates the cluster named "kubeagent"; never touches other clusters/contexts.
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

if kind get clusters 2>/dev/null | grep -qx "${CLUSTER_NAME}"; then
  echo "cluster ${CLUSTER_NAME} already exists"
  kctl get nodes -o wide
  exit 0
fi

"${REPO_ROOT}/scripts/install_gvisor.sh"
mkdir -p "${STORAGE_DIR}/postgres" "${STORAGE_DIR}/rustfs"
chmod 0700 "${STORAGE_DIR}/postgres"

RENDERED="${REPO_ROOT}/.local/kind-cluster.yaml"
sed -e "s|@NODE_IMAGE@|${NODE_IMAGE}|g" \
    -e "s|@STORAGE_DIR@|${STORAGE_DIR}|g" \
    -e "s|@GVISOR_BUNDLE@|${GVISOR_BUNDLE}|g" \
    -e "s|@REPO_ROOT@|${REPO_ROOT}|g" \
    -e "s|@PG_HOST_PORT@|${PG_HOST_PORT}|g" \
    -e "s|@S3_HOST_PORT@|${S3_HOST_PORT}|g" \
    "${REPO_ROOT}/deploy/kind/cluster.yaml.tmpl" > "${RENDERED}"

# --kubeconfig is not overridden: kind adds/updates only the kind-kubeagent context and
# does not change the current context of other clusters unless none is set.
kind create cluster --name "${CLUSTER_NAME}" --config "${RENDERED}" --wait 180s
kctl apply -f "${REPO_ROOT}/deploy/kubernetes/namespaces.yaml"
kctl apply -f "${REPO_ROOT}/deploy/kubernetes/runtimeclass.yaml"
kctl get nodes -o wide
