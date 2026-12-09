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

cp "${REPO_ROOT}/docker/app.Dockerfile" "${CTX}/Dockerfile"
# Only tracked files (their working-tree contents, uncommitted edits included): no caches,
# no .local, no untracked private files. `git add` a new source file before building.
(cd "${REPO_ROOT}" && git ls-files -z --cached --deduplicate -- src config examples |
   while IFS= read -r -d '' f; do [[ -e "${f}" ]] && printf '%s\0' "${f}"; done |
   xargs -0 cp --parents -t "${CTX}")
(cd "${REPO_ROOT}" && uv export --format requirements.txt --no-hashes --no-dev \
  --no-emit-project --locked --quiet --output-file "${CTX}/requirements-app.txt")
cp "$(command -v kubectl)" "${CTX}/kubectl"
CONTENT="$(cd "${CTX}" && find . -type f -print0 | sort -z | xargs -0 sha256sum | sha256sum | cut -c1-8)"
TAG="${APP_IMAGE_TAG:-$(git -C "${REPO_ROOT}" rev-parse --short HEAD)-${CONTENT}}"
IMAGE="kubeagent-app:${TAG}"

docker build -t "${IMAGE}" "${CTX}"
kind load docker-image "${IMAGE}" --name "${CLUSTER_NAME}" --nodes "${CLUSTER_NAME}-control-plane"
echo "${IMAGE}"
