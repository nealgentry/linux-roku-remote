"""GTK application entry point."""

from __future__ import annotations

import argparse
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gio, GLib  # noqa: E402

from roku_remote import APP_ID, APP_NAME, __version__
from roku_remote.frontend.window import RemoteWindow


class RokuRemoteApp(Adw.Application):
    def __init__(self, connect: str | None = None, quit_after_ms: int | None = None) -> None:
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.FLAGS_NONE)
        self._connect = connect
        self._quit_after_ms = quit_after_ms
        self._window: RemoteWindow | None = None

    def do_activate(self) -> None:  # noqa: N802 - GObject naming
        if self._window is None:
            self._window = RemoteWindow(self, initial_address=self._connect)
        self._window.present()
        if self._quit_after_ms is not None:
            GLib.timeout_add(self._quit_after_ms, self._quit_later)

    def _quit_later(self) -> bool:
        self.quit()
        return False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="roku-remote", description=f"{APP_NAME} for Linux")
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {__version__}")
    parser.add_argument("--connect", metavar="ADDRESS", help="Connect to a Roku at host or host:port on launch")
    parser.add_argument(
        "--quit-after",
        type=int,
        metavar="MS",
        help="Quit after the given number of milliseconds (used for launch checks)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    app = RokuRemoteApp(connect=args.connect, quit_after_ms=args.quit_after)
    return app.run(None)


if __name__ == "__main__":
    sys.exit(main())
