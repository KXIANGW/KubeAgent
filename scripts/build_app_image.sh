#!/usr/bin/env bash
# Build the trusted application image and load it into the kind control-plane node
# (the only node that runs trusted Pods). Tag = short git commit (+ "-dirty").
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
require_project_context

TAG="${APP_IMAGE_TAG:-$(git -C "${REPO_ROOT}" rev-parse --short HEAD)$(git -C "${REPO_ROOT}" diff --quiet HEAD -- src config examples || echo -dirty)}"
IMAGE="kubeagent-app:${TAG}"
CTX="$(mktemp -d)"
trap 'rm -rf "${CTX}"' EXIT

cp "${REPO_ROOT}/docker/app.Dockerfile" "${CTX}/Dockerfile"
cp -r "${REPO_ROOT}/src" "${REPO_ROOT}/config" "${REPO_ROOT}/examples" "${CTX}/"
find "${CTX}" -name __pycache__ -type d -prune -exec rm -rf {} +
(cd "${REPO_ROOT}" && uv export --format requirements.txt --no-hashes --no-dev \
  --no-emit-project --quiet --output-file "${CTX}/requirements-app.txt")
cp "$(command -v kubectl)" "${CTX}/kubectl"

docker build -t "${IMAGE}" "${CTX}"
kind load docker-image "${IMAGE}" --name "${CLUSTER_NAME}" --nodes "${CLUSTER_NAME}-control-plane"
echo "${IMAGE}"
