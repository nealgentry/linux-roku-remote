#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PREFIX="${PREFIX:-$HOME/.local}"
BINDIR="$PREFIX/bin"
DATADIR="$PREFIX/share"
APPDIR="$DATADIR/roku-remote"
DESKTOPDIR="$DATADIR/applications"
ICONDIR="$DATADIR/icons/hicolor/scalable/apps"

need_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "Missing required command: $1" >&2
    exit 1
  fi
}

need_cmd python3

python3 - <<'PY'
import sys
if sys.version_info < (3, 10):
    raise SystemExit("Python 3.10 or newer is required.")
try:
    import gi
except ImportError as exc:
    raise SystemExit("PyGObject is required. On Fedora: sudo dnf install python3-gobject gtk4 libadwaita") from exc
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Adw  # noqa: F401
print(f"Found GTK {Gtk.get_major_version()}.{Gtk.get_minor_version()} and libadwaita.")
PY

install_youtube_pairing() {
  if python3 -c "import pyytlounge" >/dev/null 2>&1; then
    echo "Found pyytlounge for YouTube TV pairing."
    return 0
  fi
  if ! python3 -m pip --version >/dev/null 2>&1; then
    echo "YouTube TV pairing needs pyytlounge. On Fedora: sudo dnf install python3-pip && python3 -m pip install --user 'pyytlounge>=3.6,<4'"
    echo "The rest of Roku Remote will still install and run without it."
    return 0
  fi
  if python3 -m pip install --user 'pyytlounge>=3.6,<4'; then
    echo "Installed pyytlounge for YouTube TV pairing."
  else
    echo "Could not install pyytlounge. The rest of Roku Remote will still work."
    echo "YouTube TV pairing can be added later with: python3 -m pip install --user 'pyytlounge>=3.6,<4'"
  fi
}

install_youtube_pairing

mkdir -p "$BINDIR" "$APPDIR" "$DESKTOPDIR" "$ICONDIR"
rm -rf "$APPDIR/roku_remote"
cp -a "$ROOT/src/roku_remote" "$APPDIR/roku_remote"
find "$APPDIR" -type d -name '__pycache__' -prune -exec rm -rf {} +

cat > "$BINDIR/roku-remote" <<EOF
#!/usr/bin/env bash
set -euo pipefail
export PYTHONPATH="$APPDIR\${PYTHONPATH:+:\$PYTHONPATH}"
exec python3 -m roku_remote "\$@"
EOF
chmod 755 "$BINDIR/roku-remote"

install -m 644 "$ROOT/data/io.github.rokuremote.RokuRemote.desktop" "$DESKTOPDIR/io.github.rokuremote.RokuRemote.desktop"
install -m 644 "$ROOT/data/io.github.rokuremote.RokuRemote.svg" "$ICONDIR/io.github.rokuremote.RokuRemote.svg"

if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "$DESKTOPDIR" >/dev/null 2>&1 || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -f -t "$DATADIR/icons/hicolor" >/dev/null 2>&1 || true
fi

echo "Installed Roku Remote to $PREFIX"
echo "Launcher: $DESKTOPDIR/io.github.rokuremote.RokuRemote.desktop"
echo "Command: $BINDIR/roku-remote"
if [[ ":$PATH:" != *":$BINDIR:"* ]]; then
  echo "Add $BINDIR to PATH if the roku-remote command is not found."
fi
