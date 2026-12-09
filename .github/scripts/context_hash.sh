#!/usr/bin/env bash
# Print the content hash (16 hex chars) of a staged image build context: SHA-256 over the
# per-file SHA-256 list, sorted in the C locale so every machine gets the same order.
# It changes exactly when a file in the context changes (file modes are not included).
set -euo pipefail
cd "${1:?usage: context_hash.sh DIR}"
find . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum | cut -c1-16
