#!/usr/bin/env bash
# Decide whether one image must be built: print "hash=<content hash>" and "build=true|false"
# (GITHUB_OUTPUT format). Unchanged means: the tag ctx-<hash> exists and `latest` points to
# the same manifest, i.e. the newest published image was built from this exact context.
# A release (v* tag) always builds; any registry error means "build" (fail safe).
set -euo pipefail

IMAGE="${1:?usage: image_plan.sh IMAGE CONTEXT_DIR}"
CONTEXT="${2:?usage: image_plan.sh IMAGE CONTEXT_DIR}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

hash="$("${HERE}/context_hash.sh" "${CONTEXT}")"
build=true
reason="release tag"
if [[ "${GITHUB_REF_TYPE:-branch}" != "tag" ]]; then
  ctx="$("${HERE}/ghcr_digest.sh" "${IMAGE}" "ctx-${hash}")"
  latest="$("${HERE}/ghcr_digest.sh" "${IMAGE}" latest)"
  if [[ -n "${ctx}" && "${ctx}" == "${latest}" ]]; then
    build=false
    reason="unchanged: latest is ctx-${hash} (${latest})"
  elif [[ -n "${ctx}" ]]; then
    reason="ctx-${hash} exists but latest is ${latest:-missing}"
  else
    reason="no image for ctx-${hash}"
  fi
fi
echo "${IMAGE}: build=${build} (${reason})" >&2
echo "hash=${hash}"
echo "build=${build}"
