#!/bin/sh
# Install the mar release binaries for this platform.
#
#   curl -fsSL https://raw.githubusercontent.com/AFK-surf/agent-runtime/main/scripts/install.sh | sh
#   curl -fsSL .../install.sh | sh -s -- --with-gui --dir /usr/local/bin
#
# Options:
#   --version vX.Y.Z  Release tag (default: $MAR_VERSION or the latest release)
#   --dir DIR         Install directory (default: $HOME/.local/bin)
#   --with-gui        Also install the mar-gui desktop client
#   --from-dir DIR    Read the archives and SHA256SUMS from DIR instead of GitHub
#
# Every archive is checked against SHA256SUMS before anything is written to DIR.
set -eu

REPO="AFK-surf/agent-runtime"
version="${MAR_VERSION:-}"
dir="${HOME:-}/.local/bin"
with_gui=0
from_dir=""

die() {
  echo "install.sh: $*" >&2
  exit 1
}

usage() {
  echo "usage: install.sh [--version vX.Y.Z] [--dir DIR] [--with-gui] [--from-dir DIR]"
}

while [ $# -gt 0 ]; do
  case "$1" in
    --version) [ $# -ge 2 ] || die "--version needs a value"; version="$2"; shift 2 ;;
    --version=*) version="${1#*=}"; shift ;;
    --dir) [ $# -ge 2 ] || die "--dir needs a value"; dir="$2"; shift 2 ;;
    --dir=*) dir="${1#*=}"; shift ;;
    --with-gui) with_gui=1; shift ;;
    --from-dir) [ $# -ge 2 ] || die "--from-dir needs a value"; from_dir="$2"; shift 2 ;;
    --from-dir=*) from_dir="${1#*=}"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; die "unknown option: $1" ;;
  esac
done

[ -n "$dir" ] || die "set --dir or HOME"

os="$(uname -s)"
arch="$(uname -m)"
case "$os/$arch" in
  Darwin/arm64|Darwin/aarch64) platform="darwin-arm64" ;;
  Linux/x86_64|Linux/amd64) platform="linux-x64" ;;
  Linux/aarch64|Linux/arm64) platform="linux-arm64" ;;
  *) die "unsupported platform $os/$arch (supported: macOS arm64, Linux x86_64 and arm64)" ;;
esac

if command -v sha256sum >/dev/null 2>&1; then
  sha256() { sha256sum "$1" | awk '{print $1}'; }
elif command -v shasum >/dev/null 2>&1; then
  sha256() { shasum -a 256 "$1" | awk '{print $1}'; }
else
  die "sha256sum or shasum is required"
fi

fetch() {
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL --retry 3 -o "$2" "$1"
  elif command -v wget >/dev/null 2>&1; then
    wget -q -O "$2" "$1"
  else
    die "curl or wget is required"
  fi
}

# macOS TMPDIR ends with a slash.
tmp_base="${TMPDIR:-/tmp}"
tmp_base="${tmp_base%/}"
work="$(mktemp -d "$tmp_base/mar-install.XXXXXX")"
stage=""
cleanup() {
  rm -rf "$work"
  if [ -n "$stage" ]; then rm -rf "$stage"; fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [ -z "$version" ] && [ -n "$from_dir" ]; then
  for f in "$from_dir"/mar-v*-"$platform".tar.gz; do
    [ -f "$f" ] || continue
    [ -z "$version" ] || die "several versions in $from_dir; pass --version"
    version="$(basename "$f")"
    version="${version#mar-}"
    version="${version%-"$platform".tar.gz}"
  done
  [ -n "$version" ] || die "no mar archive for $platform in $from_dir"
fi
if [ -z "$version" ]; then
  fetch "https://api.github.com/repos/$REPO/releases/latest" "$work/latest.json" ||
    die "could not look up the latest release; pass --version"
  version="$(sed -n 's/.*"tag_name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$work/latest.json" | head -n 1)"
fi
case "$version" in
  v[0-9]*.[0-9]*.[0-9]*) ;;
  *) die "invalid version '$version' (expected vX.Y.Z)" ;;
esac
case "$version" in
  *[!A-Za-z0-9.-]*) die "invalid version '$version'" ;;
esac

# Copy or download a release file into the work directory.
obtain() {
  if [ -n "$from_dir" ]; then
    [ -f "$from_dir/$1" ] || die "missing $from_dir/$1"
    cp "$from_dir/$1" "$work/$1"
  else
    fetch "https://github.com/$REPO/releases/download/$version/$1" "$work/$1" ||
      die "could not download $1 for $version"
  fi
}

obtain SHA256SUMS
names="mar"
if [ "$with_gui" -eq 1 ]; then names="mar mar-gui"; fi

for name in $names; do
  archive="$name-$version-$platform.tar.gz"
  obtain "$archive"
  want="$(awk -v f="$archive" '$2 == f || $2 == "*" f { print $1; exit }' "$work/SHA256SUMS")"
  [ "${#want}" -eq 64 ] || die "no checksum for $archive in SHA256SUMS"
  got="$(sha256 "$work/$archive")"
  [ "$got" = "$want" ] || die "checksum mismatch for $archive (got $got, expected $want)"
  mkdir "$work/$name.x"
  tar -xzf "$work/$archive" -C "$work/$name.x" "$name" || die "$archive does not contain $name"
  [ -f "$work/$name.x/$name" ] && [ ! -L "$work/$name.x/$name" ] || die "$archive: $name is not a regular file"
done

mkdir -p "$dir"
dir="$(CDPATH='' cd -- "$dir" && pwd)"
for name in $names; do
  # Stage inside the target directory so the final rename is atomic.
  stage="$dir/.$name.install.$$"
  cp "$work/$name.x/$name" "$stage"
  chmod 0755 "$stage"
  mv -f "$stage" "$dir/$name"
  stage=""
done

"$dir/mar" --version || die "$dir/mar does not run"
echo "Installed $(echo "$names" | sed 's/ / and /') $version to $dir"
case ":${PATH:-}:" in
  *":$dir:"*) ;;
  *) echo "Add $dir to PATH, for example: echo 'export PATH=\"$dir:\$PATH\"' >> ~/.profile" ;;
esac
