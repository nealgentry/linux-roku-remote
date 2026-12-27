"""Run blocking network work off the GTK main thread."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import TypeVar

from gi.repository import GLib

T = TypeVar("T")


def run_in_thread(
    work: Callable[[], T],
    on_success: Callable[[T], None],
    on_error: Callable[[BaseException], None],
) -> None:
    def runner() -> None:
        try:
            result = work()
        except BaseException as exc:  # noqa: BLE001 - surface every failure to the UI
            GLib.idle_add(_deliver_error, on_error, exc)
            return
        GLib.idle_add(_deliver_success, on_success, result)

    threading.Thread(target=runner, daemon=True).start()


def _deliver_success(callback: Callable[[T], None], result: T) -> bool:
    callback(result)
    return False


def _deliver_error(callback: Callable[[BaseException], None], exc: BaseException) -> bool:
    callback(exc)
    return False
