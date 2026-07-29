from __future__ import annotations

import threading
import unittest

from lpmc import (
    AxisMotionParameters,
    AxisState,
    BusNodeState,
    BusState,
    ConfigurationError,
    DriveNodeState,
    JogRequest,
    TorqueReading,
    execute_guarded_jog,
    force_safe_stop,
)


class FakeController:
    def __init__(self) -> None:
        self.master = False
        self.enabled = [False, False, False]
        self.command = [0.0, 0.0, 0.0]
        self.feedback = [0.0, 0.0, 0.0]
        self.target: list[float | None] = [None, None, None]
        self.motion_ticks = [0, 0, 0]
        self.parameters = [AxisMotionParameters(1.0, 1000.0, 10000.0, 0.0) for _ in range(3)]
        self.standard_error = [0, 0, 0]
        self.manufacturer_error = [0, 0, 0]
        self.digital_input_status = [31, 31, 31]
        self.torque = [0, 0, 0]
        self.write_count = 0

    def read_bus_state(self, slot: int = 0, expected_nodes: int | None = None) -> BusState:
        nodes = tuple(self._bus_node(node) for node in range(3))
        return BusState(slot=slot, initialized=True, node_count=3, nodes=nodes)

    def read_axes(self, axes: tuple[int, ...]) -> list[AxisState]:
        return [self.read_axis(axis) for axis in axes]

    def read_axis(self, axis: int) -> AxisState:
        if self.enabled[axis] and self.motion_ticks[axis] > 0:
            target = self.target[axis]
            assert target is not None
            remaining = target - self.feedback[axis]
            self.feedback[axis] += remaining / self.motion_ticks[axis]
            self.command[axis] = target
            self.motion_ticks[axis] -= 1
        idle = self.motion_ticks[axis] == 0
        return AxisState(
            axis=axis,
            axis_type=65,
            axis_address=axis + 1,
            enabled=self.enabled[axis],
            idle=idle,
            command_position=self.command[axis],
            feedback_position=self.feedback[axis],
            feedback_speed=0.0 if idle else 10.0,
            status_word=0,
            drive_profile=30,
            torque=TorqueReading(self.torque[axis], self.torque[axis] / 10.0, None),
        )

    def read_drive_node(self, node: int) -> DriveNodeState:
        return DriveNodeState(
            slot=0,
            node=node,
            bus_node=self._bus_node(node),
            status_word=0x1637 if self.enabled[node] else 0x1650,
            standard_error_code=self.standard_error[node],
            mode_display=8,
            manufacturer_fault_code=self.manufacturer_error[node],
            digital_input_electrical_status=self.digital_input_status[node],
            actual_position=round(self.feedback[node]),
            actual_velocity=0,
            actual_torque_per_mille=self.torque[node],
        )

    def master_enabled(self) -> bool:
        return self.master

    def set_master_enabled(self, enabled: bool) -> None:
        self.write_count += 1
        self.master = bool(enabled)

    def read_axis_motion_parameters(self, axis: int) -> AxisMotionParameters:
        return self.parameters[axis]

    def set_axis_motion_parameters(self, axis: int, parameters: AxisMotionParameters) -> None:
        if self.enabled[axis]:
            raise RuntimeError("axis must be disabled")
        self.write_count += 1
        self.parameters[axis] = parameters

    def set_axis_enabled(self, axis: int, enabled: bool) -> None:
        self.write_count += 1
        self.enabled[axis] = bool(enabled)

    def move_relative(
        self,
        axis: int,
        distance: float,
        *,
        soft_limit_min: float,
        soft_limit_max: float,
    ) -> None:
        if not self.enabled[axis]:
            raise RuntimeError("axis is disabled")
        target = self.command[axis] + distance
        if not soft_limit_min <= target <= soft_limit_max:
            raise RuntimeError("target outside limits")
        self.write_count += 1
        self.target[axis] = target
        self.motion_ticks[axis] = 2

    def stop_axis(self, axis: int, mode: int = 2) -> None:
        self.write_count += 1
        self.motion_ticks[axis] = 0
        self.command[axis] = self.feedback[axis]

    def zero_torque(self, axis: int, *, disable: bool = True) -> None:
        self.write_count += 1
        self.torque[axis] = 0
        if disable:
            self.enabled[axis] = False

    @staticmethod
    def _bus_node(node: int) -> BusNodeState:
        return BusNodeState(
            slot=0,
            node=node,
            raw_status=1,
            exists=True,
            communication_error=False,
            node_error=False,
            vendor_id=0x00100000,
            product_code=0x000C0112,
            revision=0x00010000,
            alias=0,
        )


class GuardedJogTests(unittest.TestCase):
    def test_expanded_commissioning_limits_are_accepted(self) -> None:
        request = JogRequest(
            axis=0,
            distance=100000.0,
            speed=10000.0,
            acceleration=100000.0,
            deceleration=100000.0,
            torque_limit_per_mille=1000,
            hold_seconds=30.0,
        )
        self.assertEqual(request.effective_timeout_seconds, 15.0)

    def test_values_above_expanded_limits_are_rejected(self) -> None:
        with self.assertRaises(ConfigurationError):
            JogRequest(axis=0, distance=100001.0, speed=10000.0)
        with self.assertRaises(ConfigurationError):
            JogRequest(axis=0, distance=1000.0, speed=10001.0)
        with self.assertRaises(ConfigurationError):
            JogRequest(axis=0, distance=1000.0, speed=1000.0, acceleration=100001.0)
        with self.assertRaises(ConfigurationError):
            JogRequest(axis=0, distance=1000.0, speed=1000.0, torque_limit_per_mille=1001)
        with self.assertRaises(ConfigurationError):
            JogRequest(axis=0, distance=1000.0, speed=1000.0, timeout_seconds=301.0)
        with self.assertRaises(ConfigurationError):
            JogRequest(axis=0, distance=100.0, soft_limit_min=0.0)
        with self.assertRaises(ConfigurationError):
            JogRequest(axis=0, distance=100.0, soft_limit_min=10.0, soft_limit_max=0.0)

    def test_z_scale_keeps_fifty_mm_physical_position_limits(self) -> None:
        request = JogRequest(
            axis=2,
            distance=200000.0,
            speed=20000.0,
            acceleration=200000.0,
            deceleration=200000.0,
            max_distance_counts=200000.0,
            max_speed_counts_s=20000.0,
            max_acceleration_counts_s2=200000.0,
        )
        self.assertEqual(request.effective_timeout_seconds, 15.0)
        with self.assertRaisesRegex(ConfigurationError, "distance magnitude"):
            JogRequest(
                axis=2,
                distance=200001.0,
                speed=20000.0,
                max_distance_counts=200000.0,
                max_speed_counts_s=20000.0,
                max_acceleration_counts_s2=200000.0,
            )

    def test_explicit_software_limit_rejects_target_before_move(self) -> None:
        controller = FakeController()
        result = execute_guarded_jog(
            controller,  # type: ignore[arg-type]
            JogRequest(
                axis=0,
                distance=100.0,
                speed=100.0,
                hold_seconds=0.0,
                soft_limit_min=-50.0,
                soft_limit_max=50.0,
            ),
        )
        self.assertFalse(result.succeeded)
        self.assertIn("outside explicit software limits", result.failure or "")
        self.assertIsNone(controller.target[0])
        self.assertEqual(controller.write_count, 0)
        self.assertFalse(controller.master)

    def test_absolute_target_is_resolved_from_preflight_command_position(self) -> None:
        controller = FakeController()
        controller.command[0] = 250.0
        controller.feedback[0] = 250.0
        result = execute_guarded_jog(
            controller,  # type: ignore[arg-type]
            JogRequest(
                axis=0,
                target_position=400.0,
                speed=100.0,
                hold_seconds=0.0,
                soft_limit_min=0.0,
                soft_limit_max=500.0,
            ),
        )
        self.assertTrue(result.succeeded, result)
        self.assertEqual(controller.target[0], 400.0)
        self.assertEqual(controller.feedback[0], 400.0)
        self.assertEqual(result.request.target_position, 400.0)

    def test_absolute_target_requires_limits_and_rejects_excess_delta_before_writes(self) -> None:
        with self.assertRaises(ConfigurationError):
            JogRequest(axis=0, target_position=100.0)

        controller = FakeController()
        result = execute_guarded_jog(
            controller,  # type: ignore[arg-type]
            JogRequest(
                axis=0,
                target_position=100001.0,
                speed=10000.0,
                soft_limit_min=-200000.0,
                soft_limit_max=200000.0,
            ),
        )
        self.assertFalse(result.succeeded)
        self.assertIn("distance magnitude", result.failure or "")
        self.assertEqual(controller.write_count, 0)

    def test_absolute_target_equal_to_preflight_position_does_not_write(self) -> None:
        controller = FakeController()
        controller.command[0] = 100.0
        controller.feedback[0] = 100.0
        result = execute_guarded_jog(
            controller,  # type: ignore[arg-type]
            JogRequest(
                axis=0,
                target_position=100.0,
                soft_limit_min=0.0,
                soft_limit_max=200.0,
            ),
        )
        self.assertFalse(result.succeeded)
        self.assertIn("distance magnitude", result.failure or "")
        self.assertEqual(controller.write_count, 0)

    def test_absolute_move_rejects_current_position_outside_limits_before_writes(self) -> None:
        controller = FakeController()
        controller.command[0] = 600.0
        controller.feedback[0] = 600.0
        result = execute_guarded_jog(
            controller,  # type: ignore[arg-type]
            JogRequest(
                axis=0,
                target_position=400.0,
                soft_limit_min=0.0,
                soft_limit_max=500.0,
            ),
        )
        self.assertFalse(result.succeeded)
        self.assertIn("current command position", result.failure or "")
        self.assertEqual(controller.write_count, 0)

    def test_success_restores_parameters_and_safe_state(self) -> None:
        controller = FakeController()
        original = controller.parameters[0]
        result = execute_guarded_jog(
            controller,  # type: ignore[arg-type]
            JogRequest(axis=0, distance=100.0, speed=100.0, hold_seconds=0.0),
        )
        self.assertTrue(result.succeeded, result)
        self.assertEqual(result.max_abs_torque_per_mille, 0)
        self.assertEqual(controller.feedback[0], 100.0)
        self.assertEqual(controller.parameters[0], original)
        self.assertFalse(controller.master)
        self.assertEqual(controller.enabled, [False, False, False])

    def test_negative_relative_direction_reaches_expected_target(self) -> None:
        controller = FakeController()
        controller.command[1] = 500.0
        controller.feedback[1] = 500.0
        result = execute_guarded_jog(
            controller,  # type: ignore[arg-type]
            JogRequest(axis=1, distance=-200.0, speed=100.0, hold_seconds=0.0),
        )
        self.assertTrue(result.succeeded, result)
        self.assertEqual(controller.target[1], 300.0)
        self.assertEqual(controller.feedback[1], 300.0)

    def test_active_drive_warning_is_rejected_before_writes(self) -> None:
        controller = FakeController()
        controller.standard_error[2] = 0x5444
        controller.manufacturer_error[2] = 0x09520952
        controller.digital_input_status[2] = 29
        result = execute_guarded_jog(
            controller,  # type: ignore[arg-type]
            JogRequest(axis=2, distance=10.0, speed=10.0, hold_seconds=0.0),
        )
        self.assertFalse(result.succeeded)
        self.assertIn("active error/warning", result.failure or "")
        self.assertEqual(controller.write_count, 0)
        self.assertFalse(controller.master)

    def test_axis2_known_e952_positive_escape_is_allowed(self) -> None:
        controller = FakeController()
        controller.standard_error[2] = 0x5444
        controller.manufacturer_error[2] = 0x09520952
        controller.digital_input_status[2] = 29
        result = execute_guarded_jog(
            controller,  # type: ignore[arg-type]
            JogRequest(
                axis=2,
                distance=25000.0,
                speed=5000.0,
                acceleration=10000.0,
                deceleration=10000.0,
                torque_limit_per_mille=200,
                hold_seconds=0.0,
                allow_e952_positive_escape=True,
            ),
        )
        self.assertTrue(result.succeeded, result)
        self.assertTrue(result.e952_active_after)
        self.assertEqual(controller.feedback[2], 25000.0)
        self.assertFalse(controller.master)
        self.assertFalse(controller.enabled[2])

    def test_e952_escape_request_rejects_wrong_axis_direction_and_limits(self) -> None:
        with self.assertRaises(ConfigurationError):
            JogRequest(axis=1, distance=1000.0, allow_e952_positive_escape=True)
        with self.assertRaises(ConfigurationError):
            JogRequest(axis=2, distance=-1000.0, allow_e952_positive_escape=True)
        with self.assertRaises(ConfigurationError):
            JogRequest(axis=2, distance=25001.0, speed=5000.0, allow_e952_positive_escape=True)
        with self.assertRaises(ConfigurationError):
            JogRequest(axis=2, distance=1000.0, speed=5001.0, allow_e952_positive_escape=True)
        with self.assertRaises(ConfigurationError):
            JogRequest(
                axis=2,
                distance=1000.0,
                torque_limit_per_mille=201,
                allow_e952_positive_escape=True,
            )

    def test_e952_escape_rejects_wrong_fault_code_before_writes(self) -> None:
        controller = FakeController()
        controller.standard_error[2] = 0x5444
        controller.manufacturer_error[2] = 0x09520953
        controller.digital_input_status[2] = 29
        result = execute_guarded_jog(
            controller,  # type: ignore[arg-type]
            JogRequest(axis=2, distance=1000.0, allow_e952_positive_escape=True),
        )
        self.assertFalse(result.succeeded)
        self.assertIn("active error/warning", result.failure or "")
        self.assertEqual(controller.write_count, 0)

    def test_e952_escape_rejects_unexpected_di_state_before_writes(self) -> None:
        controller = FakeController()
        controller.standard_error[2] = 0x5444
        controller.manufacturer_error[2] = 0x09520952
        controller.digital_input_status[2] = 31
        result = execute_guarded_jog(
            controller,  # type: ignore[arg-type]
            JogRequest(axis=2, distance=1000.0, allow_e952_positive_escape=True),
        )
        self.assertFalse(result.succeeded)
        self.assertIn("DI electrical status", result.failure or "")
        self.assertEqual(controller.write_count, 0)

    def test_torque_trip_runs_cleanup(self) -> None:
        controller = FakeController()
        controller.torque[0] = 201
        result = execute_guarded_jog(
            controller,  # type: ignore[arg-type]
            JogRequest(axis=0, distance=10.0, speed=10.0, torque_limit_per_mille=200, hold_seconds=0.0),
        )
        self.assertFalse(result.succeeded)
        self.assertIn("exceeds guard", result.failure or "")
        self.assertFalse(controller.master)
        self.assertFalse(controller.enabled[0])
        self.assertFalse(result.cleanup_errors)

    def test_user_stop_runs_cleanup(self) -> None:
        controller = FakeController()
        stop = threading.Event()
        stop.set()
        result = execute_guarded_jog(
            controller,  # type: ignore[arg-type]
            JogRequest(axis=0, distance=10.0, speed=10.0, hold_seconds=0.0),
            stop_event=stop,
        )
        self.assertTrue(result.stopped_by_user)
        self.assertFalse(controller.master)
        self.assertFalse(controller.enabled[0])
        self.assertFalse(result.cleanup_errors)

    def test_force_safe_stop_disables_every_axis(self) -> None:
        controller = FakeController()
        controller.master = True
        controller.enabled = [True, True, True]
        errors = force_safe_stop(controller, (0, 1, 2))  # type: ignore[arg-type]
        self.assertFalse(errors)
        self.assertFalse(controller.master)
        self.assertEqual(controller.enabled, [False, False, False])


if __name__ == "__main__":
    unittest.main()
