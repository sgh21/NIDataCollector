from __future__ import annotations

import time
import unittest

from lpmc.models import AxisKinematics, TorqueReading
from lpmc.realtime import (
    AccelerationEstimator,
    PositionMotionEstimator,
    TorqueSampler,
    symmetric_plot_scale,
    torque_plot_scale,
)


class WaveController:
    def __init__(self, *, fail: bool = False) -> None:
        self.value = 0
        self.fail = fail

    def read_drive_torques(self, axes, rated_torque_nm):
        if self.fail:
            raise RuntimeError("simulated torque read failure")
        self.value += 1
        return {
            axis: TorqueReading(
                per_mille=self.value * (axis + 1),
                percent=self.value * (axis + 1) / 10.0,
                newton_metre=self.value * (axis + 1) / 1000.0 * rated_torque_nm[axis],
            )
            for axis in axes
        }

    def read_axis_kinematics(self, axes):
        return {
            axis: AxisKinematics(
                axis=axis,
                feedback_position=self.value * 10.0 * (axis + 1),
                feedback_speed=self.value * 2.0 * (axis + 1),
            )
            for axis in axes
        }


class TorqueRealtimeTests(unittest.TestCase):
    def test_sampler_preserves_varying_raw_values_and_sequence(self) -> None:
        sampler = TorqueSampler(
            WaveController(),
            (0, 1, 2),
            {0: 1.27, 1: 1.27, 2: 1.27},
            interval_seconds=0.01,
        )
        sampler.start()
        time.sleep(0.055)
        sampler.stop()
        sampler.join(1.0)
        frames = sampler.drain()

        self.assertGreaterEqual(len(frames), 3)
        self.assertTrue(all(frame.error is None for frame in frames))
        self.assertEqual([frame.sequence for frame in frames], sorted(frame.sequence for frame in frames))
        self.assertGreater(frames[-1].readings[0].per_mille, frames[0].readings[0].per_mille)
        self.assertGreater(
            frames[-1].kinematics[0].feedback_position,
            frames[0].kinematics[0].feedback_position,
        )
        self.assertTrue(
            all(0 in frame.feedback_acceleration_counts_s2 for frame in frames)
        )
        self.assertTrue(
            all(0 in frame.estimated_feedback_speed_counts_s for frame in frames)
        )
        self.assertEqual(
            frames[-1].kinematics[0].feedback_speed,
            frames[-1].sequence * 2.0,
        )
        self.assertTrue(all(frame.read_duration_seconds >= 0 for frame in frames))

    def test_sampler_makes_read_failures_explicit(self) -> None:
        sampler = TorqueSampler(
            WaveController(fail=True),
            (0, 1, 2),
            {0: 1.27, 1: 1.27, 2: 1.27},
            interval_seconds=0.01,
        )
        sampler.start()
        time.sleep(0.025)
        sampler.stop()
        sampler.join(1.0)

        frames = sampler.drain()
        self.assertTrue(frames)
        self.assertTrue(all("simulated torque read failure" in (frame.error or "") for frame in frames))

    def test_plot_scale_reveals_small_changes_and_expands_for_peaks(self) -> None:
        self.assertEqual(torque_plot_scale([0.0, 0.00127]), 0.005)
        self.assertAlmostEqual(torque_plot_scale([-0.1, 0.2]), 0.24)
        self.assertEqual(symmetric_plot_scale([0.0], minimum=0.01), 0.01)

    def test_acceleration_estimator_uses_elapsed_time_and_low_pass_filter(self) -> None:
        estimator = AccelerationEstimator(alpha=0.25)
        first = {0: AxisKinematics(0, feedback_position=0.0, feedback_speed=0.0)}
        second = {0: AxisKinematics(0, feedback_position=1.0, feedback_speed=10.0)}
        third = {0: AxisKinematics(0, feedback_position=3.0, feedback_speed=14.0)}

        self.assertEqual(estimator.update(1.0, first), {0: 0.0})
        self.assertEqual(estimator.update(1.5, second), {0: 20.0})
        self.assertAlmostEqual(estimator.update(2.0, third)[0], 17.0)

    def test_position_estimator_rejects_signed_raw_mspeed_at_fixed_mpos(self) -> None:
        estimator = PositionMotionEstimator()
        for index in range(20):
            raw_speed = 1000.0 if index % 2 == 0 else -1000.0
            speeds, accelerations = estimator.update(
                1.0 + index * 0.02,
                {
                    0: AxisKinematics(
                        0,
                        feedback_position=5000.0,
                        feedback_speed=raw_speed,
                    )
                },
            )
            self.assertEqual(speeds[0], 0.0)
            self.assertEqual(accelerations[0], 0.0)

    def test_position_estimator_zero_latches_two_count_encoder_jitter(self) -> None:
        estimator = PositionMotionEstimator(position_deadband_counts=2.0)
        for index, position in enumerate((100.0, 101.0, 99.0, 100.0) * 5):
            speeds, accelerations = estimator.update(
                2.0 + index * 0.02,
                {0: AxisKinematics(0, position, feedback_speed=1000.0)},
            )
            self.assertEqual(speeds[0], 0.0)
            self.assertEqual(accelerations[0], 0.0)

    def test_position_estimator_preserves_real_forward_and_reverse_motion(self) -> None:
        estimator = PositionMotionEstimator(
            speed_alpha=1.0,
            acceleration_alpha=1.0,
        )
        forward_speed = 1000.0
        for index in range(15):
            speeds, _ = estimator.update(
                3.0 + index * 0.02,
                {
                    0: AxisKinematics(
                        0,
                        feedback_position=index * 20.0,
                        feedback_speed=-1000.0,
                    )
                },
            )
        self.assertAlmostEqual(speeds[0], forward_speed)

        estimator.reset()
        for index in range(15):
            speeds, _ = estimator.update(
                4.0 + index * 0.02,
                {
                    0: AxisKinematics(
                        0,
                        feedback_position=-index * 20.0,
                        feedback_speed=1000.0,
                    )
                },
            )
        self.assertAlmostEqual(speeds[0], -forward_speed)

    def test_position_estimator_resets_after_invalid_or_reversed_time(self) -> None:
        estimator = PositionMotionEstimator(speed_alpha=1.0)
        estimator.update(
            5.0,
            {0: AxisKinematics(0, 0.0, feedback_speed=0.0)},
        )
        speeds, accelerations = estimator.update(
            4.0,
            {0: AxisKinematics(0, 100.0, feedback_speed=1000.0)},
        )
        self.assertEqual(speeds[0], 0.0)
        self.assertEqual(accelerations[0], 0.0)


if __name__ == "__main__":
    unittest.main()
