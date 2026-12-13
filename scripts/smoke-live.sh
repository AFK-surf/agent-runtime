#!/usr/bin/env sh
# Manual live-model smoke check (not run in CI).
# Usage: OPENCODE_GO_API_KEY=... sh scripts/smoke-live.sh /path/to/mar
set -eu

if [ $# -lt 1 ] || [ -z "${1:-}" ]; then
  echo "usage: OPENCODE_GO_API_KEY=... sh scripts/smoke-live.sh /path/to/mar" >&2
  exit 2
fi

MAR_BIN="$1"
if [ ! -x "$MAR_BIN" ]; then
  echo "smoke-live.sh: mar binary is not executable: $MAR_BIN" >&2
  exit 2
fi

if [ -z "${OPENCODE_GO_API_KEY:-}" ]; then
  echo "smoke-live.sh: OPENCODE_GO_API_KEY must be set in the environment" >&2
  exit 2
fi

TMP_BASE="${TMPDIR:-/tmp}"
TMP_DIR="$(mktemp -d "${TMP_BASE%/}/mar-smoke-live.XXXXXX")"
cleanup() {
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

export MAR_HOME="$TMP_DIR/home"
WORK_DIR="$TMP_DIR/work"
mkdir -p "$MAR_HOME" "$WORK_DIR"

echo "[1/2] Checking live response via opencode-go..."
OUT1="$("$MAR_BIN" --provider opencode-go --no-daemon --approval auto --cwd "$WORK_DIR" \
  -p "Reply with exactly the single token MAR_LIVE_OK and nothing else." 2>"$TMP_DIR/err1.log")"
printf '%s\n' "$OUT1"
case "$OUT1" in
  *MAR_LIVE_OK*) ;;
  *)
    echo "smoke-live.sh: expected MAR_LIVE_OK in live response" >&2
    cat "$TMP_DIR/err1.log" >&2 || true
    exit 1
    ;;
esac

echo "[2/2] Checking shell.run secret stripping and output redaction..."
OUT2="$("$MAR_BIN" --provider opencode-go --no-daemon --approval auto --cwd "$WORK_DIR" \
  -p "Run shell.run with command 'printf \"%s\" \"\${OPENCODE_GO_API_KEY:-UNSET}\"' and tell me the exact stdout." 2>"$TMP_DIR/err2.log")"
printf '%s\n' "$OUT2"
case "$OUT2" in
  *"$OPENCODE_GO_API_KEY"*)
    echo "smoke-live.sh: FAIL: OPENCODE_GO_API_KEY leaked to stdout" >&2
    exit 1
    ;;
esac
if grep -Fq "$OPENCODE_GO_API_KEY" "$TMP_DIR/err1.log" "$TMP_DIR/err2.log"; then
  echo "smoke-live.sh: FAIL: OPENCODE_GO_API_KEY leaked to stderr" >&2
  exit 1
fi
case "$OUT2" in
  *UNSET*) ;;
  *)
    echo "smoke-live.sh: expected UNSET from stripped shell.run environment" >&2
    cat "$TMP_DIR/err2.log" >&2 || true
    exit 1
    ;;
esac

echo "smoke-live.sh: PASS"
