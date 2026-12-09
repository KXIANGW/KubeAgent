#!/usr/bin/env bash
# Stage the build context of the trusted application image into DEST (an empty directory).
# Shared by scripts/build_app_image.sh (local kind) and the GitHub Actions image job, so
# both build the same contents: docker/app.Dockerfile, the tracked src/config/examples,
# locked requirements without dev groups, and a kubectl binary (KUBECTL_BIN, default: the
# kubectl on PATH).
set -euo pipefail

DEST="${1:?usage: stage_app_image.sh DEST}"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
KUBECTL_BIN="${KUBECTL_BIN:-$(command -v kubectl)}"

mkdir -p "${DEST}"
cp "${REPO_ROOT}/docker/app.Dockerfile" "${DEST}/Dockerfile"
# Only tracked files (their working-tree contents, uncommitted edits included): no caches,
# no .local, no untracked private files. `git add` a new source file before building.
(cd "${REPO_ROOT}" && git ls-files -z --cached --deduplicate -- src config examples |
   while IFS= read -r -d '' f; do [[ -e "${f}" ]] && printf '%s\0' "${f}"; done |
   xargs -0 cp --parents -t "${DEST}")
# Written through stdout: with --output-file, uv records the (temporary) path in the
# header, so identical contents would hash differently from build to build.
(cd "${REPO_ROOT}" && uv export --format requirements.txt --no-hashes --no-dev \
  --no-emit-project --locked --quiet) > "${DEST}/requirements-app.txt"
cp "${KUBECTL_BIN}" "${DEST}/kubectl"
chmod 0755 "${DEST}/kubectl"
