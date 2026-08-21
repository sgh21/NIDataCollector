from __future__ import annotations

import unittest

import numpy as np

from nidata_collector.ui.plot_resampling import (
    StreamingAntiAliasResampler,
    build_resample_plan,
)


class StreamingAntiAliasResamplerTests(unittest.TestCase):
    INPUT_RATE_HZ = 25_600.0
    MAX_OUTPUT_RATE_HZ = 409.6

    def test_ten_second_vibration_plan_outputs_400_hz(self) -> None:
        plan = build_resample_plan(self.INPUT_RATE_HZ, self.MAX_OUTPUT_RATE_HZ)

        self.assertEqual(plan.stage_factors, (8, 8))
        self.assertEqual(plan.decimation_factor, 64)
        self.assertAlmostEqual(plan.output_sample_rate_hz, 400.0)
        self.assertAlmostEqual(plan.passband_hz, 160.0)

    def test_quarter_second_vibration_plan_outputs_12800_hz(self) -> None:
        plan = build_resample_plan(self.INPUT_RATE_HZ, 4096 / 0.25)

        self.assertEqual(plan.stage_factors, (2,))
        self.assertEqual(plan.decimation_factor, 2)
        self.assertAlmostEqual(plan.output_sample_rate_hz, 12_800.0)
        self.assertAlmostEqual(plan.passband_hz, 5120.0)

    def test_passband_preserves_7000_rpm_fundamental(self) -> None:
        frequency_hz = 7000.0 / 60.0
        output, output_rate = self._resample_sine(frequency_hz)

        amplitude = estimate_sine_amplitude(output, output_rate, frequency_hz, skip_s=1.0)

        self.assertGreater(amplitude, 0.95)
        self.assertLess(amplitude, 1.05)

    def test_high_frequency_alias_is_suppressed(self) -> None:
        source_frequency_hz = 2037.89
        output, output_rate = self._resample_sine(source_frequency_hz)
        alias_frequency_hz = abs(source_frequency_hz - round(source_frequency_hz / output_rate) * output_rate)

        alias_amplitude = estimate_sine_amplitude(
            output,
            output_rate,
            alias_frequency_hz,
            skip_s=1.0,
        )

        self.assertLess(alias_amplitude, 1e-3)

    def test_chunked_processing_matches_single_block(self) -> None:
        rng = np.random.default_rng(12345)
        values = rng.normal(size=25_600)

        whole = StreamingAntiAliasResampler()
        whole.configure(self.INPUT_RATE_HZ, self.MAX_OUTPUT_RATE_HZ)
        expected = whole.process(values)

        chunked = StreamingAntiAliasResampler()
        chunked.configure(self.INPUT_RATE_HZ, self.MAX_OUTPUT_RATE_HZ)
        actual = np.concatenate(
            [chunked.process(values[start : start + 256]) for start in range(0, len(values), 256)]
        )

        np.testing.assert_allclose(actual, expected, rtol=1e-12, atol=1e-12)

    def test_no_decimation_returns_values_unchanged(self) -> None:
        values = np.arange(20, dtype=np.float64)
        resampler = StreamingAntiAliasResampler()
        changed = resampler.configure(10.0, 20.0)

        output = resampler.process(values)

        self.assertTrue(changed)
        np.testing.assert_array_equal(output, values)

    def _resample_sine(self, frequency_hz: float) -> tuple[np.ndarray, float]:
        duration_s = 5.0
        time_s = np.arange(int(self.INPUT_RATE_HZ * duration_s)) / self.INPUT_RATE_HZ
        values = np.sin(2.0 * np.pi * frequency_hz * time_s)
        resampler = StreamingAntiAliasResampler()
        resampler.configure(self.INPUT_RATE_HZ, self.MAX_OUTPUT_RATE_HZ)
        chunks = [
            resampler.process(values[start : start + 256])
            for start in range(0, len(values), 256)
        ]
        return np.concatenate(chunks), resampler.output_sample_rate_hz


def estimate_sine_amplitude(
    values: np.ndarray,
    sample_rate_hz: float,
    frequency_hz: float,
    *,
    skip_s: float,
) -> float:
    start = int(round(skip_s * sample_rate_hz))
    samples = np.asarray(values[start:], dtype=np.float64)
    time_s = np.arange(start, start + samples.size, dtype=np.float64) / sample_rate_hz
    projection = np.sum(samples * np.exp(-2j * np.pi * frequency_hz * time_s))
    return float(2.0 * abs(projection) / samples.size)


if __name__ == "__main__":
    unittest.main()
