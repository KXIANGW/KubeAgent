#!/usr/bin/env bash
# Download a pinned, checksum-verified gVisor bundle into the project (.local/gvisor).
# No host system directories are touched; kind extraMounts expose it to worker nodes.
set -euo pipefail

GVISOR_VERSION="${GVISOR_VERSION:-20261130.0}"
ARCH="$(uname -m)"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEST="${REPO_ROOT}/.local/gvisor/${GVISOR_VERSION}"
URL="https://storage.googleapis.com/gvisor/releases/release/${GVISOR_VERSION}/${ARCH}"
ARCHIVE="gvisor.tar.zstd"

if [[ -x "${DEST}/bundle/runsc" && -x "${DEST}/bundle/containerd-shim-runsc-v1" ]]; then
  echo "gVisor ${GVISOR_VERSION} already present at ${DEST}/bundle"
  "${DEST}/bundle/runsc" --version | head -1
  exit 0
fi

mkdir -p "${DEST}"
cd "${DEST}"
curl -fsSLo "${ARCHIVE}" "${URL}/${ARCHIVE}"
curl -fsSLo "${ARCHIVE}.sha512" "${URL}/${ARCHIVE}.sha512"
# The .sha512 file names the archive; verify against the downloaded file explicitly.
expected="$(awk '{print $1}' "${ARCHIVE}.sha512")"
actual="$(sha512sum "${ARCHIVE}" | awk '{print $1}')"
if [[ "${expected}" != "${actual}" ]]; then
  echo "sha512 mismatch for ${ARCHIVE}" >&2
  exit 1
fi
echo "sha512 OK: ${actual}"

rm -rf bundle.tmp && mkdir bundle.tmp
zstd -dc "${ARCHIVE}" | tar -x -C bundle.tmp --no-same-owner
# Reject links/devices in the bundle before using it.
if find bundle.tmp ! -type f ! -type d | grep -q .; then
  echo "unexpected non-regular entries in bundle" >&2
  find bundle.tmp ! -type f ! -type d >&2
  exit 1
fi
rm -rf bundle && mv bundle.tmp bundle
chmod -R a+rX bundle
echo "${actual}  ${ARCHIVE}" > SHA512SUMS.verified
find bundle -maxdepth 3 | sort
