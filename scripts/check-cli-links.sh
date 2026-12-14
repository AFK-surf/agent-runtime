#!/bin/sh
# Fail when the mar CLI binary links a GUI or GPU library (Linux: ldd, macOS: otool -L),
# or, on Linux, the libm it does not use.
# Usage: sh scripts/check-cli-links.sh PATH_TO_MAR
set -eu
[ $# -eq 1 ] && [ -f "$1" ] || { echo "usage: sh scripts/check-cli-links.sh PATH_TO_MAR" >&2; exit 2; }
case "$(uname -s)" in
  Linux)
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
