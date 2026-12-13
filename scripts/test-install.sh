#!/bin/sh
# Offline test of scripts/install.sh against locally packed release archives.
# Usage: sh scripts/test-install.sh PATH_TO_MAR
set -eu
[ $# -eq 1 ] && [ -x "$1" ] || { echo "usage: sh scripts/test-install.sh PATH_TO_MAR" >&2; exit 2; }
root="$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)"
bin="$1"
case "$(uname -s)/$(uname -m)" in
  Darwin/arm64|Darwin/aarch64) platform="darwin-arm64" ;;
  Linux/x86_64|Linux/amd64) platform="linux-x64" ;;
  Linux/aarch64|Linux/arm64) platform="linux-arm64" ;;
  *) echo "test-install.sh: skipped on $(uname -s)/$(uname -m)"; exit 0 ;;
esac
version="v$(sed -n 's/^version[[:space:]]*=[[:space:]]*"\(.*\)"/\1/p' "$root/packages/agent_cli/pion.toml" | head -n 1)"
# macOS TMPDIR ends with a slash.
tmp_base="${TMPDIR:-/tmp}"
tmp_base="${tmp_base%/}"
work="$(mktemp -d "$tmp_base/mar-install-test.XXXXXX")"
trap 'rm -rf "$work"' EXIT

fail() {
  echo "test-install.sh: $*" >&2
  exit 1
}

sums() {
  (cd "$1" && for f in *.tar.gz; do
    if command -v sha256sum >/dev/null 2>&1; then sha256sum "$f"; else shasum -a 256 "$f"; fi
  done) > "$1/SHA256SUMS"
}

release="$work/release"
mkdir -p "$release" "$work/pack"
cp "$bin" "$work/pack/mar"
# A stand-in for the desktop client: only its presence and mode are checked.
printf '#!/bin/sh\necho mar-gui\n' > "$work/pack/mar-gui"
tar -czf "$release/mar-$version-$platform.tar.gz" -C "$work/pack" mar
tar -czf "$release/mar-gui-$version-$platform.tar.gz" -C "$work/pack" mar-gui
sums "$release"

out="$work/bin"
sh "$root/scripts/install.sh" --from-dir "$release" --dir "$out" --with-gui > "$work/log" 2>&1 ||
  { cat "$work/log" >&2; fail "install from a verified directory failed"; }
cmp -s "$bin" "$out/mar" || fail "installed mar differs from the archive"
[ -x "$out/mar" ] && [ -x "$out/mar-gui" ] || fail "installed binaries are not executable"
"$out/mar" --version | grep -q "^mar " || fail "installed mar --version"
want_out="$(CDPATH='' cd -- "$out" && pwd)"
grep -qF "Add $want_out to PATH" "$work/log" || fail "missing PATH hint"
for f in "$out"/* "$out"/.[!.]*; do
  case "$f" in "$out/mar"|"$out/mar-gui"|"$out/*"|"$out/.[!.]*") ;; *) fail "left $f in $out" ;; esac
done

sh "$root/scripts/install.sh" --from-dir "$release" --version "$version" --dir "$work/explicit" > /dev/null ||
  fail "install with an explicit version failed"
[ ! -e "$work/explicit/mar-gui" ] || fail "installed mar-gui without --with-gui"

# Tampered checksums, archives and missing entries must fail before writing anything.
bad="$work/bad"
check_rejects() {
  if sh "$root/scripts/install.sh" --from-dir "$bad" --dir "$work/rejected" > "$work/bad.log" 2>&1; then
    fail "accepted $1"
  fi
  [ ! -e "$work/rejected/mar" ] || fail "wrote mar despite $1"
}
cp -R "$release" "$bad"
# Flip the first hex digit of every checksum.
awk '{ c = substr($1, 1, 1); print (c == "0" ? "1" : "0") substr($0, 2) }' "$release/SHA256SUMS" > "$bad/SHA256SUMS"
check_rejects "a tampered SHA256SUMS"
grep -q "checksum mismatch" "$work/bad.log" || fail "unexpected tampered-checksum error: $(cat "$work/bad.log")"
cp "$release/SHA256SUMS" "$bad/SHA256SUMS"
printf 'x' >> "$bad/mar-$version-$platform.tar.gz"
check_rejects "a tampered archive"
cp "$release/mar-$version-$platform.tar.gz" "$bad/"
grep -v "mar-$version-" "$release/SHA256SUMS" > "$bad/SHA256SUMS" || true
check_rejects "a missing checksum entry"
rm -f "$bad/SHA256SUMS"
check_rejects "a missing SHA256SUMS"
if sh "$root/scripts/install.sh" --from-dir "$release" --version "latest" --dir "$work/rejected" > /dev/null 2>&1; then
  fail "accepted an invalid version"
fi
echo "install.sh: verified install, explicit version, and 5 rejected inputs ($platform $version)"
