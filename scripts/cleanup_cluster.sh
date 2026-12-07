#!/usr/bin/env bash
# Delete ONLY the project kind cluster. Host-backed storage under .local/storage is kept
# unless --purge-storage is given explicitly (destroys PostgreSQL/RustFS data).
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

if kind get clusters 2>/dev/null | grep -qx "${CLUSTER_NAME}"; then
  kind delete cluster --name "${CLUSTER_NAME}"
else
  echo "cluster ${CLUSTER_NAME} not present"
fi
if [[ "${1:-}" == "--purge-storage" ]]; then
  echo "purging ${STORAGE_DIR}"
  rm -rf "${STORAGE_DIR}"
  # The accounts lived in that database; their passwords are no longer valid.
  rm -f "${REPO_ROOT}/.local/secrets/demo-users.txt"
fi
