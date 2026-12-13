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
if [[ $(uname -s) == Linux ]]; then
  echo "[$SECONDS s] ldd $tmp/mar"
  ldd "$tmp/mar" | tee "$tmp/linked-libraries"
  if grep -Eiq 'lib(gtk|gdk|cairo|pango|epoxy|EGL|GLES|GL[.]so|GLX|OpenGL|wayland|X11|vulkan)' "$tmp/linked-libraries"; then
    echo "mar must not link GUI or GPU libraries" >&2
    exit 1
  fi
fi
echo "All checks passed in ${SECONDS}s"
