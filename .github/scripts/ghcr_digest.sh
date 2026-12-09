#!/usr/bin/env bash
# Print the manifest digest of ghcr.io/OWNER/NAME:TAG, or nothing if the tag does not
# exist or the registry cannot be read. Uses GHCR_USER/GHCR_TOKEN when set (private
# packages), else anonymous access (public packages). Never fails: callers treat an empty
# answer as "unknown" and rebuild.
set -uo pipefail

IMAGE="${1:?usage: ghcr_digest.sh ghcr.io/OWNER/NAME TAG}"
TAG="${2:?usage: ghcr_digest.sh ghcr.io/OWNER/NAME TAG}"
REPO="${IMAGE#ghcr.io/}"
SCOPE="https://ghcr.io/token?scope=repository:${REPO}:pull"

token_from() { python3 -c 'import json,sys; print(json.load(sys.stdin).get("token", ""))'; }
token=""
if [[ -n "${GHCR_TOKEN:-}" ]]; then
  token="$(curl -fsS -u "${GHCR_USER:-token}:${GHCR_TOKEN}" "${SCOPE}" 2>/dev/null | token_from 2>/dev/null)"
fi
if [[ -z "${token}" ]]; then
  token="$(curl -fsS "${SCOPE}" 2>/dev/null | token_from 2>/dev/null)"
fi
[[ -n "${token}" ]] || exit 0

curl -fsSI \
  -H "Authorization: Bearer ${token}" \
  -H "Accept: application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json" \
  "https://ghcr.io/v2/${REPO}/manifests/${TAG}" 2>/dev/null |
  tr -d '\r' | awk -F': ' 'tolower($1) == "docker-content-digest" {print $2}'
exit 0
