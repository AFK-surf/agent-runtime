#!/usr/bin/env bash
# Run the same locked gates locally and in CI.
set -euo pipefail
cd "$(dirname "$0")/.."
SECONDS=0
env_setup=$(sh scripts/ensure-pionc.sh --env)
eval "$env_setup"
if [[ "$PION_BUILD_SHA" != "$(cat TOOLCHAIN)" ]]; then
  echo "Expected the pinned Pion toolchain" >&2
  exit 1
fi
echo "Pion $PION_BUILD_SHA"
pionc --version
tmp=$(mktemp -d "${TMPDIR:-/tmp}/mar-check.XXXXXXXX")
trap 'rm -rf "$tmp"' EXIT

run() {
  echo "[$SECONDS s] $*"
  "$@"
}

run pionc fmt --check --json .
run python3 scripts/check-source.py
run pionc check --locked --include-tests --json .
run pionc test --locked --json .
run pionc test --release --locked --json .
run pionc check --locked --json apps/mar_gui_app
run pionc check --locked --json apps/mar_gui_shots
run pionc build --release --locked packages/agent_cli -o "$tmp/mar"
run "$tmp/mar" --version
run sh scripts/check-cli-links.sh "$tmp/mar"
run sh scripts/test-install.sh "$tmp/mar"
echo "All checks passed in ${SECONDS}s"
