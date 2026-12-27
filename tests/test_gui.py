from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.mock_roku import MockRoku

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"), "No graphical display")
class GuiImportTests(unittest.TestCase):
    def test_gtk_window_module_imports(self) -> None:
        from roku_remote.frontend.application import RokuRemoteApp
        from roku_remote.frontend.window import RemoteWindow

        self.assertTrue(callable(RokuRemoteApp))
        self.assertTrue(callable(RemoteWindow))


@unittest.skipUnless(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"), "No graphical display")
class GuiLaunchTests(unittest.TestCase):
    def test_app_launches_and_connects_to_mock(self) -> None:
        mock = MockRoku().start()
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT / "src")
        try:
            with tempfile.TemporaryDirectory() as config_home:
                env["XDG_CONFIG_HOME"] = config_home
                completed = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "roku_remote",
                        "--connect",
                        mock.address,
                        "--quit-after",
                        "4000",
                    ],
                    cwd=ROOT,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=16,
                )
        finally:
            mock.stop()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertNotIn("Traceback", completed.stderr)
