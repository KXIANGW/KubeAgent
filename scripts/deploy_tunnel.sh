#!/usr/bin/env bash
# Deploy the Cloudflare Tunnel connector (public access) into kubeagent-system.
#   scripts/deploy_tunnel.sh
# Token: the file .local/secrets/cloudflare-tunnel-token (mode 600, git-ignored; another
# path via TUNNEL_TOKEN_FILE) or, when that file does not exist, stdin. It goes to the
# Secret kubeagent-cloudflared through stdin and is never printed or put in argv.
# Without either, an existing Secret is kept (re-deploy after a manifest change).
# The public hostname is configured in the Cloudflare dashboard (docs/guide/setup.md).
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
require_project_context

TOKEN_FILE="${TUNNEL_TOKEN_FILE:-${REPO_ROOT}/.local/secrets/cloudflare-tunnel-token}"
token=""
if [[ -f "${TOKEN_FILE}" ]]; then
  token="$(tr -d '[:space:]' < "${TOKEN_FILE}")"
elif [[ ! -t 0 ]]; then
  token="$(tr -d '[:space:]')"
fi

if [[ -n "${token}" ]]; then
  # A tunnel token is base64 JSON {"a": account, "t": tunnel id, "s": secret}: catch a
  # wrong paste (e.g. the whole install command) before deploying it.
  if ! printf '%s' "${token}" | python3 -c '
import base64, json, sys
raw = sys.stdin.read()
d = json.loads(base64.b64decode(raw + "=" * (-len(raw) % 4), validate=True))
sys.exit(0 if isinstance(d, dict) and {"a", "t", "s"} <= d.keys() else 1)' 2>/dev/null; then
    echo "the tunnel token is not valid (expected the token string only)" >&2
    exit 1
  fi
  printf '%s' "${token}" | kctl -n kubeagent-system create secret generic kubeagent-cloudflared \
    --from-file=token=/dev/stdin --dry-run=client -o yaml | kctl apply -f - >/dev/null
  unset token
  echo "Secret kubeagent-cloudflared updated"
elif ! kctl -n kubeagent-system get secret kubeagent-cloudflared >/dev/null 2>&1; then
  echo "no tunnel token: write it to ${TOKEN_FILE} (mode 600) or pipe it on stdin" >&2
  exit 1
fi

# Policies first: the connector must never run without its egress restriction.
"${REPO_ROOT}/scripts/apply_network_policy.sh" >/dev/null
kctl apply -f "${REPO_ROOT}/deploy/kubernetes/cloudflared.yaml"
# The token is read at start: restart so a changed token takes effect.
kctl -n kubeagent-system rollout restart deploy/kubeagent-cloudflared >/dev/null
kctl -n kubeagent-system rollout status deploy/kubeagent-cloudflared --timeout=180s
