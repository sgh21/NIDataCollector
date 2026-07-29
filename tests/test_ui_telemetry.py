from __future__ import annotations

import time
import tkinter as tk
import unittest

from lpmc.models import AxisKinematics
from lpmc.realtime import TorqueFrame
from lpmc.ui import TelemetryPlots


class TelemetryPlotTests(unittest.TestCase):
    def setUp(self) -> None:
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display is unavailable: {exc}")
        self.root.withdraw()
        self.plots = TelemetryPlots(
            self.root,
            {0: "X", 1: "Y", 2: "Z"},
            {0: 2000.0, 1: 2000.0, 2: 4000.0},
        )

    def tearDown(self) -> None:
        if hasattr(self, "plots"):
            self.plots.destroy()
        if hasattr(self, "root"):
            self.root.destroy()

    def test_position_samples_are_absolute_mpos_even_after_clear(self) -> None:
        first_time = time.monotonic() + 1.0
        self.plots.add_frame(
            TorqueFrame(
                first_time,
                {},
                {0: AxisKinematics(0, feedback_position=200.0, feedback_speed=0.0)},
            )
        )
        self.assertEqual(self.plots.plots["position"].samples[0][-1][1], 0.1)

        self.plots.clear()
        self.plots.add_frame(
            TorqueFrame(
                time.monotonic() + 1.0,
                {},
                {0: AxisKinematics(0, feedback_position=600.0, feedback_speed=0.0)},
            )
        )

        self.assertEqual(self.plots.plots["position"].samples[0][-1][1], 0.3)
        self.assertNotIn("displacement", self.plots.plots)

        self.plots.add_frame(
            TorqueFrame(
                time.monotonic() + 2.0,
                {},
                {2: AxisKinematics(2, feedback_position=4000.0, feedback_speed=0.0)},
            )
        )
        self.assertEqual(self.plots.plots["position"].samples[2][-1][1], 1.0)

    def test_speed_plot_uses_mpos_estimate_instead_of_raw_mspeed(self) -> None:
        timestamp = time.monotonic() + 1.0
        self.plots.add_frame(
            TorqueFrame(
                timestamp,
                {},
                {0: AxisKinematics(0, feedback_position=0.0, feedback_speed=-1000.0)},
                estimated_feedback_speed_counts_s={0: 200.0},
                feedback_acceleration_counts_s2={0: 400.0},
            )
        )

        self.assertEqual(self.plots.plots["speed"].samples[0][-1][1], 0.1)
        self.assertEqual(
            self.plots.plots["acceleration"].samples[0][-1][1],
            0.2,
        )


if __name__ == "__main__":
    unittest.main()
