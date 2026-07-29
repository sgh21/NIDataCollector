from __future__ import annotations

import unittest

from lpmc.ui_units import (
    convert_linear_text,
    convert_linear_texts,
    convert_torque_text,
)


class UIUnitConversionTests(unittest.TestCase):
    def test_position_group_converts_all_quantities_and_preserves_blank_limits(self) -> None:
        values = convert_linear_texts(
            ("0.5", "1", "10", "20", "", "  "), "mm", "counts", 2000
        )
        self.assertEqual(values, ("1000", "2000", "20000", "40000", "", ""))
        self.assertEqual(
            convert_linear_texts(values, "counts", "mm", 2000),
            ("0.5", "1", "10", "20", "", ""),
        )

    def test_invalid_linear_field_rejects_group_before_caller_mutation(self) -> None:
        original = ("0.5", "invalid", "10")
        with self.assertRaises(ValueError):
            convert_linear_texts(original, "mm", "counts", 2000)
        self.assertEqual(original, ("0.5", "invalid", "10"))
        with self.assertRaises(ValueError):
            convert_linear_text("nan", "mm", "counts", 2000)

    def test_torque_target_converts_without_per_mille_rounding(self) -> None:
        newton_metres = convert_torque_text("10", "%", "N·m", 1.27)
        self.assertEqual(newton_metres, "0.127")
        self.assertEqual(convert_torque_text(newton_metres, "N·m", "%", 1.27), "10")
        self.assertEqual(convert_torque_text("", "%", "N·m", 1.27), "")


if __name__ == "__main__":
    unittest.main()
