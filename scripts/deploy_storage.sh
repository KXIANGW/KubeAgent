#!/usr/bin/env bash
# Generate local-only credentials (git-ignored) and deploy PostgreSQL + RustFS.
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
require_project_context

umask 077
mkdir -p "${SECRETS_DIR}"
gen() { [[ -s "$1" ]] || python3 -c "import secrets;print(secrets.token_urlsafe($2),end='')" > "$1"; }
gen "${SECRETS_DIR}/postgres_password" 24
gen "${SECRETS_DIR}/s3_access_key" 12
gen "${SECRETS_DIR}/s3_secret_key" 30

kctl -n kubeagent-storage create secret generic postgres-auth \
  --from-file=password="${SECRETS_DIR}/postgres_password" --dry-run=client -o yaml | kctl apply -f -
kctl -n kubeagent-storage create secret generic rustfs-auth \
  --from-file=access-key="${SECRETS_DIR}/s3_access_key" \
  --from-file=secret-key="${SECRETS_DIR}/s3_secret_key" --dry-run=client -o yaml | kctl apply -f -

# Host-side env for the trusted application during development (loopback ports only).
cat > "${SECRETS_DIR}/kubeagent.env" <<ENV
KUBEAGENT_DATABASE_URL=postgresql://kubeagent:$(cat "${SECRETS_DIR}/postgres_password")@127.0.0.1:${PG_HOST_PORT}/kubeagent
KUBEAGENT_S3_ENDPOINT=http://127.0.0.1:${S3_HOST_PORT}
KUBEAGENT_S3_ACCESS_KEY=$(cat "${SECRETS_DIR}/s3_access_key")
KUBEAGENT_S3_SECRET_KEY=$(cat "${SECRETS_DIR}/s3_secret_key")
KUBEAGENT_S3_BUCKET=kubeagent-workspaces
ENV

for img in postgres:17.12-alpine rustfs/rustfs:1.0.7; do
  kind load docker-image "${img}" --name "${CLUSTER_NAME}" --nodes "${CLUSTER_NAME}-control-plane" >/dev/null
done
sed -e "s|@HOST_UID@|$(id -u)|g" -e "s|@HOST_GID@|$(id -g)|g" \
  "${REPO_ROOT}/deploy/kubernetes/storage.yaml" | kctl apply -f -
kctl -n kubeagent-storage rollout status deploy/postgres --timeout=180s
kctl -n kubeagent-storage rollout status deploy/rustfs --timeout=180s
