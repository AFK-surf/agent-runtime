#!/bin/sh
# Fail when the mar CLI binary links a GUI or GPU library (Linux: ldd, macOS: otool -L),
# or, on Linux, the libm it does not use.
# Usage: sh scripts/check-cli-links.sh [--static] PATH_TO_MAR
set -eu
static=false
if [ "${1:-}" = --static ]; then
  static=true
  shift
  [ "$(uname -s)" = Linux ] || { echo "--static requires Linux" >&2; exit 2; }
fi
[ $# -eq 1 ] && [ -f "$1" ] || { echo "usage: sh scripts/check-cli-links.sh [--static] PATH_TO_MAR" >&2; exit 2; }
case "$(uname -s)" in
  Linux)
    elf="$(LC_ALL=C readelf -W -h -l -d "$1")"
    if ! printf '%s\n' "$elf" | grep -Eq 'Type:[[:space:]]+(EXEC|DYN)'; then
      echo "expected an ELF executable" >&2
      exit 1
    fi
    if ! printf '%s\n' "$elf" | grep -E '^[[:space:]]*INTERP[[:space:]]|[(]NEEDED[)]' >/dev/null; then
      echo "static ELF: no INTERP or NEEDED"
      exit 0
    fi
    if "$static"; then
      echo "expected a static ELF without INTERP or NEEDED" >&2
      exit 1
    fi
    links="$(ldd "$1")"
    pattern='lib(gtk|gdk|cairo|pango|epoxy|EGL|GLES|GL[.]so|GLX|OpenGL|wayland|X11|vulkan)'
    ;;
  Darwin)
    links="$(otool -L "$1")"
    pattern='(AppKit|Metal|QuartzCore|CoreGraphics|Cocoa|SwiftUI|UIKit|OpenGL)[.]framework'
    ;;
  *)
    echo "check-cli-links.sh: no link check on $(uname -s)"
    exit 0
    ;;
esac
printf '%s\n' "$links"
if printf '%s\n' "$links" | grep -Eiq "$pattern"; then
  echo "mar must not link GUI or GPU libraries" >&2
  exit 1
fi
if [ "$(uname -s)" = Linux ] && printf '%s\n' "$links" | grep -Eq 'libm[.]so'; then
  echo "mar must not carry unused libm.so" >&2
  exit 1
fi
