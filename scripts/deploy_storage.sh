#!/usr/bin/env bash
# Deploy PostgreSQL + RustFS with the storage credentials from the git-ignored .env
# (generated there on first use; see .env.example).
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
require_project_context

(cd "${REPO_ROOT}" && uv run --quiet python -m kubeagent.config ensure-secrets)
eval "$(cd "${REPO_ROOT}" && uv run --quiet python -m kubeagent.config shell --secrets)"

# Secrets go to the API server via stdin (not argv, not files on disk).
kctl -n kubeagent-storage create secret generic postgres-auth \
  --from-env-file=<(printf 'password=%s\n' "${POSTGRES_PASSWORD}") \
  --dry-run=client -o yaml | kctl apply -f -
kctl -n kubeagent-storage create secret generic rustfs-auth \
  --from-env-file=<(printf 'access-key=%s\nsecret-key=%s\n' "${S3_ACCESS_KEY}" "${S3_SECRET_KEY}") \
  --dry-run=client -o yaml | kctl apply -f -
unset POSTGRES_PASSWORD S3_ACCESS_KEY S3_SECRET_KEY

for img in postgres:17.12-alpine rustfs/rustfs:1.0.7; do
  kind load docker-image "${img}" --name "${CLUSTER_NAME}" --nodes "${CLUSTER_NAME}-control-plane" >/dev/null
done
sed -e "s|@HOST_UID@|$(id -u)|g" -e "s|@HOST_GID@|$(id -g)|g" \
  "${REPO_ROOT}/deploy/kubernetes/storage.yaml" | kctl apply -f -
kctl -n kubeagent-storage rollout status deploy/postgres --timeout=180s
kctl -n kubeagent-storage rollout status deploy/rustfs --timeout=180s
