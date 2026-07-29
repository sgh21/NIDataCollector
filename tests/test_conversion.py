from __future__ import annotations

import unittest

from lpmc.conversion import (
    counts_to_mm,
    mm_to_counts,
    motor_rpm_from_command_speed,
    sv630n_profile_velocity_raw_from_command_speed,
    torque_nm_to_per_mille,
    torque_per_mille_to_nm,
    torque_per_mille_to_percent,
    torque_percent_to_per_mille,
)
from lpmc.errors import ConfigurationError


class ConversionTests(unittest.TestCase):
    def test_measured_position_scaling(self) -> None:
        self.assertEqual(counts_to_mm(1000, 2000), 0.5)
        self.assertEqual(mm_to_counts(0.5, 2000), 1000)
        self.assertEqual(mm_to_counts(-1.25, 2000), -2500)

    def test_torque_scaling_for_127_nm_motor(self) -> None:
        self.assertEqual(torque_percent_to_per_mille(10), 100)
        self.assertEqual(torque_per_mille_to_percent(-100), -10)
        self.assertAlmostEqual(torque_per_mille_to_nm(100, 1.27), 0.127)
        self.assertEqual(torque_nm_to_per_mille(-0.127, 1.27), -100)

    def test_sv630n_speed_limit_scaling(self) -> None:
        # Confirmed machine scale: 10000 command counts per motor revolution.
        # 2000 counts/s is 0.2 r/s = 12 rpm and 0x607F=0.2*2^20.
        self.assertEqual(motor_rpm_from_command_speed(2000, 10000), 12.0)
        self.assertEqual(
            sv630n_profile_velocity_raw_from_command_speed(2000, 10000),
            209715,
        )
        self.assertEqual(
            sv630n_profile_velocity_raw_from_command_speed(10000, 10000),
            1048576,
        )
        self.assertEqual(motor_rpm_from_command_speed(40000, 10000), 240.0)
        self.assertEqual(
            sv630n_profile_velocity_raw_from_command_speed(40000, 10000),
            4194304,
        )

    def test_invalid_scale_is_rejected(self) -> None:
        with self.assertRaises(ConfigurationError):
            counts_to_mm(1000, 0)
        with self.assertRaises(ConfigurationError):
            torque_nm_to_per_mille(0.1, -1.0)


if __name__ == "__main__":
    unittest.main()
