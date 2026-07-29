from __future__ import annotations

import unittest
from dataclasses import replace
from pathlib import Path

from lpmc.config import MachineConfig
from lpmc.errors import ConfigurationError


ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config" / "machine.toml"


class MachineConfigTests(unittest.TestCase):
    def test_repository_mapping_is_fixed_to_xyz_positive_directions(self) -> None:
        config = MachineConfig.load(CONFIG_PATH)

        self.assertTrue(config.axis_mapping_confirmed)
        self.assertTrue(config.ethercat.auto_initialize_on_control_connect)
        self.assertEqual(config.ethercat.expected_node_count, 3)
        self.assertEqual(config.ethercat.vendor_id, 0x00100000)
        self.assertEqual(config.ethercat.product_code, 0x000C0112)
        self.assertEqual(config.ethercat.revision, 0x00010000)
        self.assertEqual(config.torque_defaults.target_percent, 20.0)
        self.assertEqual(config.torque_defaults.max_actual_percent, 50.0)
        self.assertEqual(config.torque_defaults.ramp_percent_per_second, 5.0)
        self.assertEqual(config.torque_defaults.torque_fall_percent_per_second, 100.0)
        self.assertEqual(config.torque_defaults.hold_seconds, 8.0)
        self.assertEqual(config.torque_defaults.max_displacement_mm, 5.0)
        self.assertEqual(config.torque_defaults.max_speed_mm_per_second, 20.0)
        self.assertEqual(config.position_limits.max_step_mm, 50.0)
        self.assertEqual(config.position_limits.max_speed_mm_per_second, 5.0)
        self.assertEqual(config.position_limits.max_acceleration_mm_per_second2, 50.0)
        self.assertEqual(config.axes, (0, 1, 2))
        expected = {
            0: ("X", "X+", "0 - X / X+", 2000.0),
            1: ("Y", "Y+", "1 - Y / Y+", 2000.0),
            2: ("Z", "Z+", "2 - Z / Z+", 4000.0),
        }
        for axis, (
            name,
            positive_direction,
            selector_label,
            counts_per_mm,
        ) in expected.items():
            axis_config = config.axis_config[axis]
            self.assertTrue(axis_config.mapping_confirmed)
            self.assertEqual(axis_config.name, name)
            self.assertEqual(axis_config.positive_direction, positive_direction)
            self.assertEqual(axis_config.selector_label, selector_label)
            self.assertEqual(axis_config.direction_label(1), positive_direction)
            self.assertEqual(axis_config.direction_label(-1), f"{name}-")
            self.assertEqual(axis_config.rated_torque_nm, 1.27)
            self.assertEqual(axis_config.counts_per_mm, counts_per_mm)
            self.assertEqual(axis_config.command_counts_per_motor_revolution, 10000.0)
            self.assertEqual(axis_config.units, 1.0)

    def test_confirmed_mapping_rejects_an_axis_name_mismatch(self) -> None:
        config = MachineConfig.load(CONFIG_PATH)
        invalid_axes = dict(config.axis_config)
        invalid_axes[2] = replace(invalid_axes[2], name="Axis 2")
        invalid_config = replace(config, axis_config=invalid_axes)

        with self.assertRaisesRegex(ConfigurationError, "axis 2 must map to Z"):
            invalid_config._validate()

    def test_torque_defaults_cannot_exceed_speed_hard_limit(self) -> None:
        config = MachineConfig.load(CONFIG_PATH)
        invalid_defaults = replace(
            config.torque_defaults,
            max_speed_mm_per_second=20.1,
        )

        with self.assertRaisesRegex(ConfigurationError, "max_speed_mm_per_second"):
            replace(config, torque_defaults=invalid_defaults)._validate()


if __name__ == "__main__":
    unittest.main()
