#!/usr/bin/env bash
# Apply project NetworkPolicies. The node network CIDR comes from the docker "kind" network.
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
require_project_context
CIDR="$(docker network inspect kind --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}' \
  | tr ' ' '\n' | grep -E '^[0-9]+\.' | head -1)"
[[ -n "${CIDR}" ]] || { echo "cannot determine kind IPv4 network" >&2; exit 1; }
sed "s|@NODE_NETWORK_CIDR@|${CIDR}|" "${REPO_ROOT}/deploy/kubernetes/networkpolicy.yaml" | kctl apply -f -
