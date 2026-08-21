from __future__ import annotations

import unittest

from lpmc import SafetyError, ZMotionController
from lpmc.native import Handle


class FakeNative:
    def __init__(self, *, ignore_negative_speed_write: bool = False) -> None:
        self.ignore_negative_speed_write = ignore_negative_speed_write
        self.axis_enabled = 0
        self.axis_type = 65
        self.drive_profile = 30.0
        self.max_drive_torque = 3000
        self.dac = 0.0
        self.master = 0.0
        self.dpos = [200.0, 201.0, 202.0]
        self.mpos = [100.0, 101.0, 102.0]
        self.sdo = {
            (0x607F, 0): 104857600,
            (0x2007, 0x14): 3000,
            (0x2007, 0x15): 3000,
            (0x6072, 0): 3000,
            (0x60E0, 0): 3000,
            (0x60E1, 0): 3000,
        }

    def get_int(self, name: str, _handle: Handle, _axis: int) -> int:
        if name == "ZAux_Direct_GetAxisEnable":
            return self.axis_enabled
        if name == "ZAux_Direct_GetAtype":
            return self.axis_type
        if name == "ZAux_BusCmd_GetMaxDriveTorque":
            return self.max_drive_torque
        if name == "ZAux_Direct_GetIfIdle":
            return 1
        if name == "ZAux_Direct_GetAxisStatus":
            return 0
        raise AssertionError(name)

    def set_int(self, name: str, _handle: Handle, _axis: int, value: int) -> None:
        if name == "ZAux_Direct_SetAtype":
            self.axis_type = int(value)
            return
        if name == "ZAux_BusCmd_SetMaxDriveTorque":
            self.max_drive_torque = int(value)
            return
        raise AssertionError(name)

    def get_parameter(self, _handle: Handle, name: str, _axis: int) -> float:
        if name == "DRIVE_PROFILE":
            return self.drive_profile
        if name == "WDOG":
            return self.master
        raise AssertionError(name)

    def set_parameter(self, _handle: Handle, name: str, _axis: int, value: float) -> None:
        if name != "DRIVE_PROFILE":
            raise AssertionError(name)
        self.drive_profile = float(value)

    def read_sdo_axis(
        self,
        _handle: Handle,
        _axis: int,
        index: int,
        subindex: int,
        _data_type: int,
    ) -> int:
        return self.sdo[(index, subindex)]

    def write_sdo_axis(
        self,
        _handle: Handle,
        _axis: int,
        index: int,
        subindex: int,
        _data_type: int,
        value: int,
    ) -> None:
        if self.ignore_negative_speed_write and (index, subindex) == (0x2007, 0x15):
            return
        self.sdo[(index, subindex)] = int(value)

    def set_float(self, name: str, _handle: Handle, _axis: int, value: float) -> None:
        if name == "ZAux_Direct_SetDAC":
            self.dac = float(value)
            return
        if name == "ZAux_Direct_SetDpos":
            self.dpos[_axis] = float(value)
            return
        if name == "ZAux_Direct_SetMpos":
            self.mpos[_axis] = float(value)
            return
        raise AssertionError(name)

    def get_float(self, name: str, _handle: Handle, axis: int) -> float:
        if name == "ZAux_Direct_GetDpos":
            return self.dpos[axis]
        if name == "ZAux_Direct_GetMpos":
            return self.mpos[axis]
        if name == "ZAux_Direct_GetMspeed":
            return 10.0 * (axis + 1)
        raise AssertionError(name)


def controller_with(native: FakeNative) -> ZMotionController:
    controller = ZMotionController()
    controller._native = native  # type: ignore[assignment]
    controller._handle = Handle(1)
    return controller


class CoordinateNative:
    def __init__(self, *, ignore_axis: int | None = None) -> None:
        self.ignore_axis = ignore_axis
        self.dpos = {0: 10.0, 1: 20.0, 2: 30.0}
        self.mpos = {0: 11.0, 1: 21.0, 2: 31.0}

    def get_parameter(self, _handle: Handle, name: str, _axis: int) -> float:
        if name == "WDOG":
            return 0.0
        raise AssertionError(name)

    def get_int(self, name: str, _handle: Handle, _axis: int) -> int:
        values = {
            "ZAux_Direct_GetAxisEnable": 0,
            "ZAux_Direct_GetIfIdle": 1,
            "ZAux_Direct_GetAxisStatus": 0,
            "ZAux_Direct_GetAtype": 65,
        }
        try:
            return values[name]
        except KeyError as exc:
            raise AssertionError(name) from exc

    def get_float(self, name: str, _handle: Handle, axis: int) -> float:
        if name == "ZAux_Direct_GetDpos":
            return self.dpos[axis]
        if name == "ZAux_Direct_GetMpos":
            return self.mpos[axis]
        raise AssertionError(name)

    def set_float(
        self, name: str, _handle: Handle, axis: int, value: float
    ) -> None:
        if self.ignore_axis == axis and name == "ZAux_Direct_SetMpos":
            return
        if name == "ZAux_Direct_SetDpos":
            self.dpos[axis] = float(value)
            return
        if name == "ZAux_Direct_SetMpos":
            self.mpos[axis] = float(value)
            return
        raise AssertionError(name)


class CoupledCoordinateNative(CoordinateNative):
    """Model old firmware where writing MPOS also refreshes DPOS."""

    def __init__(self) -> None:
        super().__init__()
        self.writes: list[tuple[str, int, float]] = []

    def set_float(
        self, name: str, _handle: Handle, axis: int, value: float
    ) -> None:
        self.writes.append((name, axis, float(value)))
        if name == "ZAux_Direct_SetMpos":
            self.mpos[axis] = float(value)
            self.dpos[axis] = 0.0
            return
        super().set_float(name, _handle, axis, value)


class TorqueControllerConfigurationTests(unittest.TestCase):
    def test_lightweight_kinematics_reads_only_mpos_and_mspeed(self) -> None:
        controller = controller_with(FakeNative())

        feedback = controller.read_axis_kinematics((0, 1, 2))

        self.assertEqual(feedback[0].feedback_position, 100.0)
        self.assertEqual(feedback[1].feedback_speed, 20.0)
        self.assertEqual(feedback[2].feedback_position, 102.0)

    def test_speed_limits_are_snapshotted_written_verified_and_restored(self) -> None:
        native = FakeNative()
        controller = controller_with(native)
        original = controller.read_torque_axis_configuration(0)

        self.assertEqual(original.max_profile_velocity_raw, 104857600)
        self.assertEqual(original.internal_positive_speed_limit_rpm, 3000)
        self.assertEqual(original.internal_negative_speed_limit_rpm, 3000)

        controller.configure_torque_axis(
            0,
            drive_profile=30,
            max_torque_per_mille=50,
            max_profile_velocity_raw=209715,
            internal_speed_limit_rpm=12,
            positive_torque_limit_per_mille=50,
            negative_torque_limit_per_mille=50,
        )

        self.assertEqual(native.axis_type, 67)
        self.assertEqual(native.sdo[(0x607F, 0)], 209715)
        self.assertEqual(native.sdo[(0x2007, 0x14)], 12)
        self.assertEqual(native.sdo[(0x2007, 0x15)], 12)

        controller.restore_torque_axis_configuration(0, original)

        self.assertEqual(native.axis_type, 65)
        self.assertEqual(native.sdo[(0x607F, 0)], 104857600)
        self.assertEqual(native.sdo[(0x2007, 0x14)], 3000)
        self.assertEqual(native.sdo[(0x2007, 0x15)], 3000)

    def test_coordinate_write_requires_safe_state_and_verifies_both_positions(self) -> None:
        native = FakeNative()
        controller = controller_with(native)

        controller.set_axes_coordinates(
            {0: (0.0, 0.0), 2: (8000.0, 7999.0)}
        )

        self.assertEqual(native.dpos, [0.0, 201.0, 8000.0])
        self.assertEqual(native.mpos, [0.0, 101.0, 7999.0])

        native.master = 1.0
        with self.assertRaisesRegex(SafetyError, "WDOG"):
            controller.set_axes_coordinates({0: (1.0, 1.0)})

    def test_speed_limit_readback_mismatch_is_rejected_before_enable(self) -> None:
        controller = controller_with(FakeNative(ignore_negative_speed_write=True))

        with self.assertRaisesRegex(SafetyError, "speed-limit readback mismatch"):
            controller.configure_torque_axis(
                0,
                drive_profile=30,
                max_torque_per_mille=50,
                max_profile_velocity_raw=209715,
                internal_speed_limit_rpm=12,
            )

    def test_coordinate_update_sets_both_positions_without_motion(self) -> None:
        native = CoordinateNative()
        controller = controller_with(native)  # type: ignore[arg-type]

        controller.set_axes_coordinates(
            {0: (0.0, 0.0), 1: (-100.0, -101.0), 2: (400.0, 401.0)}
        )

        self.assertEqual(native.dpos, {0: 0.0, 1: -100.0, 2: 400.0})
        self.assertEqual(native.mpos, {0: 0.0, 1: -101.0, 2: 401.0})

    def test_coordinate_update_retries_with_dpos_last_for_coupled_firmware(
        self,
    ) -> None:
        native = CoupledCoordinateNative()
        controller = controller_with(native)  # type: ignore[arg-type]

        controller.set_axes_coordinates({2: (-119987.0, -119987.0)})

        self.assertEqual(native.dpos[2], -119987.0)
        self.assertEqual(native.mpos[2], -119987.0)
        self.assertEqual(
            native.writes,
            [
                ("ZAux_Direct_SetDpos", 2, -119987.0),
                ("ZAux_Direct_SetMpos", 2, -119987.0),
                ("ZAux_Direct_SetMpos", 2, -119987.0),
                ("ZAux_Direct_SetDpos", 2, -119987.0),
            ],
        )

    def test_coordinate_readback_failure_rolls_back_every_axis(self) -> None:
        native = CoordinateNative(ignore_axis=1)
        controller = controller_with(native)  # type: ignore[arg-type]
        original_dpos = dict(native.dpos)
        original_mpos = dict(native.mpos)

        with self.assertRaisesRegex(SafetyError, "readback mismatch"):
            controller.set_axes_coordinates(
                {0: (0.0, 0.0), 1: (0.0, 0.0), 2: (0.0, 0.0)}
            )

        self.assertEqual(native.dpos, original_dpos)
        self.assertEqual(native.mpos, original_mpos)


if __name__ == "__main__":
    unittest.main()
