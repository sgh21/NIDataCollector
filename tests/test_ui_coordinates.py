from __future__ import annotations

import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

from lpmc.ui import MotionControlUI


class CoordinateUITests(unittest.TestCase):
    def setUp(self) -> None:
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display is unavailable: {exc}")
        self.root.withdraw()
        self.temporary = tempfile.TemporaryDirectory()
        state_path = Path(self.temporary.name) / "coordinate_state.json"
        self.path_patch = patch("lpmc.ui.COORDINATE_STATE_PATH", state_path)
        self.path_patch.start()
        self.ui = MotionControlUI(self.root)

    def tearDown(self) -> None:
        if hasattr(self, "ui"):
            self.ui._stop_sampler()
            self.ui.controller.close()
        if hasattr(self, "path_patch"):
            self.path_patch.stop()
        if hasattr(self, "temporary"):
            self.temporary.cleanup()
        if hasattr(self, "root"):
            self.root.destroy()

    def test_origin_controls_start_disabled_and_z_uses_4000_counts_per_mm(self) -> None:
        self.assertEqual(self.ui.config.axis_config[0].counts_per_mm, 2000.0)
        self.assertEqual(self.ui.config.axis_config[1].counts_per_mm, 2000.0)
        self.assertEqual(self.ui.config.axis_config[2].counts_per_mm, 4000.0)
        self.assertEqual(str(self.ui.coordinate_set_origin_button["state"]), "disabled")
        self.assertEqual(str(self.ui.coordinate_restore_button["state"]), "disabled")
        self.assertEqual(str(self.ui.coordinate_return_button["state"]), "disabled")


if __name__ == "__main__":
    unittest.main()
