#!/usr/bin/env bash
# Shrink the Pion CAS to what this CI job used, right before it is saved.
# The checks and the pionc call live in .github/scripts/pack_ci_cas.py; this finds
# pionc and a Python (python3 on Linux and macOS, python on the Windows runner).
# Any failure exits nonzero so the caller skips the save.
set -euo pipefail
cd "$(dirname "$0")/.."
if ! command -v pionc >/dev/null 2>&1; then
  eval "$(sh scripts/ensure-pionc.sh --env)"
fi
for py in python3 python; do
  if "$py" -c 'import sys; sys.exit(sys.version_info < (3, 8))' >/dev/null 2>&1; then
    exec "$py" -B .github/scripts/pack_ci_cas.py
  fi
done
echo "pack-ci-cas: no Python 3.8+ found" >&2
exit 1
