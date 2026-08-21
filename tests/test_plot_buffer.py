from __future__ import annotations

import unittest

import numpy as np

from nidata_collector.ui.qt_app import PlotBuffer


class PlotBufferTests(unittest.TestCase):
    def test_quarter_second_window_preserves_2khz_waveform(self) -> None:
        sample_rate_hz = 25_600.0
        values = np.sin(
            2.0
            * np.pi
            * 2000.0
            * np.arange(int(sample_rate_hz), dtype=np.float64)
            / sample_rate_hz
        )
        buffer = PlotBuffer("g")

        for start in range(0, values.size, 256):
            end = min(values.size, start + 256)
            time_s = np.arange(start, end, dtype=np.float64) / sample_rate_hz
            buffer.append(
                time_s,
                values[start:end],
                window_s=0.25,
                source_sample_rate_hz=sample_rate_hz,
                max_points=4096,
        )

        segments = buffer.display_segments()
        display_values = np.concatenate([segment[1] for segment in segments])

        self.assertEqual(buffer.output_sample_rate_hz, 12_800.0)
        self.assertEqual(buffer.passband_hz, 5120.0)
        self.assertEqual(buffer.capacity, 3200)
        self.assertEqual(buffer.count, 3200)
        self.assertGreater(float(np.std(display_values)), 0.65)
        self.assertLess(float(np.std(display_values)), 0.75)

    def test_ring_wrap_keeps_latest_window(self) -> None:
        buffer = PlotBuffer("g")
        sample_rate_hz = 100.0
        values = np.arange(1200, dtype=np.float64)

        for start in range(0, values.size, 17):
            end = min(values.size, start + 17)
            time_s = np.arange(start, end, dtype=np.float64) / sample_rate_hz
            buffer.append(
                time_s,
                values[start:end],
                window_s=10.0,
                source_sample_rate_hz=sample_rate_hz,
                max_points=4096,
        )

        segments = buffer.display_segments()
        display_values = np.concatenate([segment[1] for segment in segments])

        np.testing.assert_array_equal(display_values, values[-1000:])


if __name__ == "__main__":
    unittest.main()
