#!/usr/bin/env bash
set -euo pipefail

PREFIX="${PREFIX:-$HOME/.local}"
rm -f "$PREFIX/bin/roku-remote"
rm -rf "$PREFIX/share/roku-remote"
rm -f "$PREFIX/share/applications/io.github.rokuremote.RokuRemote.desktop"
rm -f "$PREFIX/share/icons/hicolor/scalable/apps/io.github.rokuremote.RokuRemote.svg"

if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "$PREFIX/share/applications" >/dev/null 2>&1 || true
fi

echo "Removed Roku Remote from $PREFIX"
echo "Saved devices remain in \${XDG_CONFIG_HOME:-\$HOME/.config}/roku-remote"
