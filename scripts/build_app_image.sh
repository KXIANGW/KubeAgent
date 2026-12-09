#!/usr/bin/env bash
# Build the trusted application image and load it into the kind control-plane node
# (the only node that runs trusted Pods). Tag = short git commit + hash of the whole build
# context, so a rebuilt image never reuses the tag of different contents
# (imagePullPolicy: Never would keep running the old image).
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
require_project_context

CTX="$(mktemp -d)"
trap 'rm -rf "${CTX}"' EXIT

"${REPO_ROOT}/scripts/stage_app_image.sh" "${CTX}"
CONTENT="$(cd "${CTX}" && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum | cut -c1-8)"
TAG="${APP_IMAGE_TAG:-$(git -C "${REPO_ROOT}" rev-parse --short HEAD)-${CONTENT}}"
IMAGE="kubeagent-app:${TAG}"

docker build -t "${IMAGE}" "${CTX}"
kind load docker-image "${IMAGE}" --name "${CLUSTER_NAME}" --nodes "${CLUSTER_NAME}-control-plane"
echo "${IMAGE}"
