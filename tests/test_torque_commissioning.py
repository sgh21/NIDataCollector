from __future__ import annotations

import threading
import unittest

from lpmc import (
    AxisState,
    BusNodeState,
    BusState,
    ConfigurationError,
    DriveNodeState,
    SafetyError,
    SmoothTorqueProfile,
    TorqueAxisConfiguration,
    TorqueReading,
    TorqueTestRequest,
    TorqueTestSample,
    execute_guarded_torque,
)


class FakeTorqueController:
    def __init__(self) -> None:
        self.master = False
        self.enabled = [False, False, False]
        self.axis_types = [65, 65, 65]
        self.profiles = [30, 30, 30]
        self.modes = [8, 8, 8]
        self.positions = [0.0, 0.0, 0.0]
        self.speeds = [0.0, 0.0, 0.0]
        self.actual_torque = [0, 0, 0]
        self.fast_actual_torque = [0, 0, 0]
        self.standard_error = [0, 0, 0]
        self.manufacturer_error = [0, 0, 0]
        self.commands = [0, 0, 0]
        self.command_history: list[int] = []
        self.drive_targets = [0, 0, 0]
        self.dac_commands = [0.0, 0.0, 0.0]
        self.drive_target_follows = True
        self.dac_follows = True
        self.drive_target_stops_after_probe = False
        self.dac_stops_after_probe = False
        self.fast_feedback_follows = True
        self.position_step_per_nonzero_command = 0.0
        self.write_count = 0
        self.restored = False
        self.last_torque_configuration: dict[str, object] | None = None
        self.original = TorqueAxisConfiguration(
            axis_type=65,
            drive_profile=30,
            max_profile_velocity_raw=300000,
            internal_positive_speed_limit_rpm=3000,
            internal_negative_speed_limit_rpm=3000,
            max_torque_per_mille=1000,
            positive_torque_limit_per_mille=1000,
            negative_torque_limit_per_mille=1000,
            controller_max_drive_torque_per_mille=1000,
        )

    def read_bus_state(self, slot: int = 0, expected_nodes: int | None = None) -> BusState:
        return BusState(
            slot=slot,
            initialized=True,
            node_count=3,
            nodes=tuple(self._bus_node(axis) for axis in range(3)),
        )

    def read_axes(self, axes: tuple[int, ...]) -> list[AxisState]:
        return [self.read_axis(axis) for axis in axes]

    def read_axis(self, axis: int, rated_torque_nm: float | None = None) -> AxisState:
        raw = self.fast_actual_torque[axis]
        return AxisState(
            axis=axis,
            axis_type=self.axis_types[axis],
            axis_address=axis + 1,
            enabled=self.enabled[axis],
            idle=True,
            command_position=self.positions[axis],
            feedback_position=self.positions[axis],
            feedback_speed=self.speeds[axis],
            status_word=0,
            drive_profile=self.profiles[axis],
            torque=TorqueReading(
                raw,
                raw / 10.0,
                None if rated_torque_nm is None else raw / 1000.0 * rated_torque_nm,
            ),
        )

    def read_drive_node(self, node: int) -> DriveNodeState:
        return DriveNodeState(
            slot=0,
            node=node,
            bus_node=self._bus_node(node),
            status_word=0x1637 if self.enabled[node] else 0x1650,
            standard_error_code=self.standard_error[node],
            mode_display=self.modes[node],
            manufacturer_fault_code=self.manufacturer_error[node],
            digital_input_electrical_status=31,
            actual_position=round(self.positions[node]),
            actual_velocity=round(self.speeds[node]),
            actual_torque_per_mille=self.actual_torque[node],
        )

    def master_enabled(self) -> bool:
        return self.master

    def set_master_enabled(self, enabled: bool) -> None:
        self.write_count += 1
        self.master = bool(enabled)

    def read_torque_axis_configuration(self, axis: int) -> TorqueAxisConfiguration:
        return self.original

    def configure_torque_axis(self, axis: int, **kwargs: object) -> None:
        if self.enabled[axis]:
            raise RuntimeError("axis must be disabled")
        self.write_count += 1
        self.last_torque_configuration = kwargs
        self.axis_types[axis] = 67
        self.profiles[axis] = 30
        self.modes[axis] = 10

    def set_axis_enabled(self, axis: int, enabled: bool) -> None:
        self.write_count += 1
        self.enabled[axis] = bool(enabled)

    def set_torque_per_mille(
        self,
        axis: int,
        target_per_mille: int,
        *,
        max_abs_per_mille: int,
    ) -> None:
        if abs(target_per_mille) > max_abs_per_mille:
            raise RuntimeError("target above limit")
        self.write_count += 1
        self.commands[axis] = target_per_mille
        self.command_history.append(target_per_mille)
        beyond_probe = abs(target_per_mille) > 10
        if self.dac_follows and not (self.dac_stops_after_probe and beyond_probe):
            self.dac_commands[axis] = float(target_per_mille)
        if self.drive_target_follows and not (
            self.drive_target_stops_after_probe and beyond_probe
        ):
            self.drive_targets[axis] = target_per_mille
        self.actual_torque[axis] = target_per_mille
        if self.fast_feedback_follows:
            self.fast_actual_torque[axis] = target_per_mille
        if target_per_mille:
            self.positions[axis] += self.position_step_per_nonzero_command

    def read_torque_command_path(self, axis: int) -> tuple[float, int]:
        return self.dac_commands[axis], self.drive_targets[axis]

    def zero_torque(self, axis: int, *, disable: bool = True) -> None:
        self.write_count += 1
        self.commands[axis] = 0
        self.command_history.append(0)
        self.dac_commands[axis] = 0.0
        self.drive_targets[axis] = 0
        self.actual_torque[axis] = 0
        self.fast_actual_torque[axis] = 0
        if disable:
            self.enabled[axis] = False

    def restore_torque_axis_configuration(
        self,
        axis: int,
        configuration: TorqueAxisConfiguration,
    ) -> None:
        if self.enabled[axis]:
            raise RuntimeError("axis must be disabled")
        self.write_count += 1
        self.axis_types[axis] = configuration.axis_type
        self.profiles[axis] = configuration.drive_profile
        self.modes[axis] = 8
        self.restored = True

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


def request(**overrides: object) -> TorqueTestRequest:
    values: dict[str, object] = {
        "axis": 0,
        "target_per_mille": 20,
        "max_actual_per_mille": 100,
        "command_counts_per_motor_revolution": 10000.0,
        "hold_seconds": 0.1,
        "ramp_per_mille_per_second": 1000.0,
        "torque_fall_per_mille_per_second": 1000.0,
        "max_displacement_counts": 100.0,
        "max_feedback_speed_counts_s": 100.0,
        "poll_interval_seconds": 0.02,
    }
    values.update(overrides)
    return TorqueTestRequest(**values)  # type: ignore[arg-type]


class TorqueCommissioningTests(unittest.TestCase):
    def test_success_restores_csp_after_confirmed_hold_and_unload(self) -> None:
        controller = FakeTorqueController()
        result = execute_guarded_torque(controller, request())  # type: ignore[arg-type]

        self.assertTrue(result.succeeded, result)
        self.assertTrue(result.probe_command_path_verified)
        self.assertTrue(result.target_command_path_verified)
        self.assertTrue(result.target_reached)
        self.assertTrue(result.hold_completed)
        self.assertTrue(result.normal_unload_completed)
        self.assertAlmostEqual(result.hold_elapsed_seconds, 0.1)
        self.assertEqual(result.target_controller_dac_per_mille, 20.0)
        self.assertEqual(result.target_drive_target_per_mille, 20)
        self.assertTrue(controller.restored)
        self.assertEqual(controller.axis_types[0], 65)
        self.assertEqual(controller.profiles[0], 30)
        self.assertEqual(controller.commands[0], 0)
        self.assertFalse(controller.enabled[0])
        self.assertFalse(controller.master)
        self.assertEqual(
            controller.last_torque_configuration,
            {
                "drive_profile": 30,
                "max_torque_per_mille": 100,
                "max_profile_velocity_raw": 10486,
                "internal_speed_limit_rpm": 1,
                "positive_torque_limit_per_mille": 100,
                "negative_torque_limit_per_mille": 100,
            },
        )

    def test_physical_speed_guard_calculates_drive_limits(self) -> None:
        configured = request(max_feedback_speed_counts_s=2000.0)
        self.assertEqual(configured.motor_speed_limit_rpm, 12.0)
        self.assertEqual(configured.internal_speed_limit_rpm, 12)
        self.assertEqual(configured.max_profile_velocity_raw, 209715)

    def test_expanded_twenty_mm_s_speed_limit_and_hard_boundary(self) -> None:
        configured = request(max_feedback_speed_counts_s=40000.0)
        self.assertEqual(configured.motor_speed_limit_rpm, 240.0)
        self.assertEqual(configured.internal_speed_limit_rpm, 240)
        self.assertEqual(configured.max_profile_velocity_raw, 4194304)
        with self.assertRaisesRegex(ConfigurationError, "max_feedback_speed_counts_s"):
            request(max_feedback_speed_counts_s=40001.0)

    def test_z_scale_uses_same_physical_torque_guards(self) -> None:
        configured = request(
            axis=2,
            allow_vertical_axis=True,
            max_displacement_counts=200000.0,
            max_feedback_speed_counts_s=80000.0,
            displacement_hard_limit_counts=200000.0,
            feedback_speed_hard_limit_counts_s=80000.0,
        )
        self.assertEqual(configured.motor_speed_limit_rpm, 480.0)
        self.assertEqual(configured.internal_speed_limit_rpm, 480)
        self.assertEqual(configured.max_profile_velocity_raw, 8388608)
        with self.assertRaisesRegex(ConfigurationError, "max_feedback_speed_counts_s"):
            request(
                axis=2,
                allow_vertical_axis=True,
                max_feedback_speed_counts_s=80001.0,
                feedback_speed_hard_limit_counts_s=80000.0,
            )

    def test_constant_torque_defaults_use_confirmed_values(self) -> None:
        configured = TorqueTestRequest(
            axis=0,
            target_per_mille=10,
            max_actual_per_mille=50,
            command_counts_per_motor_revolution=10000.0,
        )
        self.assertEqual(configured.hold_seconds, 8.0)
        self.assertEqual(configured.ramp_per_mille_per_second, 50.0)
        self.assertEqual(configured.torque_fall_per_mille_per_second, 1000.0)
        self.assertEqual(configured.max_displacement_counts, 10000.0)
        self.assertEqual(configured.max_feedback_speed_counts_s, 40000.0)

    def test_smooth_profile_has_expected_start_midpoint_and_end(self) -> None:
        profile = SmoothTorqueProfile(
            start_per_mille=10,
            end_per_mille=200,
            max_rate_per_mille_per_second=50.0,
            start_time=0.0,
        )

        self.assertEqual(profile.duration_seconds, 5.7)
        self.assertEqual(profile.update(0.0).command_per_mille, 10)
        self.assertEqual(profile.update(2.85).command_per_mille, 105)
        self.assertEqual(profile.update(5.7).command_per_mille, 200)
        self.assertTrue(profile.update(5.7).complete)

    def test_hold_timer_starts_only_after_target_confirmation(self) -> None:
        controller = FakeTorqueController()
        samples: list[TorqueTestSample] = []
        result = execute_guarded_torque(
            controller,
            request(hold_seconds=0.12),
            on_sample=samples.append,
        )  # type: ignore[arg-type]

        holding = [sample for sample in samples if sample.phase == "holding"]
        confirming = [sample for sample in samples if sample.phase == "target-confirming"]
        self.assertTrue(result.succeeded, result)
        self.assertTrue(confirming)
        self.assertTrue(holding)
        self.assertLess(holding[0].hold_elapsed_seconds, 0.05)
        self.assertGreaterEqual(result.hold_elapsed_seconds, 0.12)
        self.assertGreater(result.elapsed_seconds, result.hold_elapsed_seconds + 0.15)

    def test_holding_samples_keep_exact_target_command(self) -> None:
        controller = FakeTorqueController()
        samples: list[TorqueTestSample] = []
        result = execute_guarded_torque(
            controller,
            request(target_per_mille=-20, hold_seconds=0.12),
            on_sample=samples.append,
        )  # type: ignore[arg-type]

        holding = [sample for sample in samples if sample.phase == "holding"]
        self.assertTrue(result.succeeded, result)
        self.assertTrue(holding)
        self.assertEqual({sample.commanded_per_mille for sample in holding}, {-20})
        self.assertTrue(all(sample.drive_target_per_mille == -20 for sample in holding))
        self.assertTrue(all(sample.controller_dac_per_mille == -20.0 for sample in holding))

    def test_normal_unload_is_monotonic_and_reaches_zero(self) -> None:
        controller = FakeTorqueController()
        result = execute_guarded_torque(
            controller,
            request(target_per_mille=50),
        )  # type: ignore[arg-type]

        self.assertTrue(result.succeeded, result)
        target_index = controller.command_history.index(50)
        unloading = controller.command_history[target_index:]
        self.assertIn(0, unloading)
        self.assertTrue(
            all(left >= right for left, right in zip(unloading, unloading[1:])),
            unloading,
        )

    def test_target_readback_must_follow_after_probe_succeeds(self) -> None:
        controller = FakeTorqueController()
        controller.drive_target_stops_after_probe = True

        result = execute_guarded_torque(controller, request())  # type: ignore[arg-type]

        self.assertFalse(result.succeeded)
        self.assertTrue(result.probe_command_path_verified)
        self.assertFalse(result.target_command_path_verified)
        self.assertIn("0x6071", result.failure or "")
        self.assertTrue(controller.restored)
        self.assertEqual(controller.commands[0], 0)
        self.assertFalse(controller.enabled[0])
        self.assertFalse(controller.master)

    def test_controller_dac_must_follow_one_percent_probe(self) -> None:
        controller = FakeTorqueController()
        controller.dac_follows = False

        result = execute_guarded_torque(controller, request())  # type: ignore[arg-type]

        self.assertFalse(result.succeeded)
        self.assertIn("DAC readback", result.failure or "")
        self.assertFalse(result.probe_command_path_verified)
        self.assertTrue(controller.restored)
        self.assertFalse(controller.enabled[0])
        self.assertFalse(controller.master)

    def test_direct_6077_and_fast_feedback_peaks_remain_distinguishable(self) -> None:
        controller = FakeTorqueController()
        controller.fast_feedback_follows = False

        result = execute_guarded_torque(controller, request())  # type: ignore[arg-type]

        self.assertTrue(result.succeeded, result)
        self.assertGreater(result.max_abs_actual_per_mille, 0)
        self.assertEqual(result.max_abs_fast_actual_per_mille, 0)

    def test_drive_fault_is_rejected_before_writes(self) -> None:
        controller = FakeTorqueController()
        controller.standard_error[1] = 0x1234
        result = execute_guarded_torque(controller, request())  # type: ignore[arg-type]
        self.assertFalse(result.succeeded)
        self.assertIn("active error", result.failure or "")
        self.assertEqual(controller.write_count, 0)

    def test_speed_guard_trips_and_restores(self) -> None:
        controller = FakeTorqueController()
        controller.speeds[0] = 101.0
        result = execute_guarded_torque(controller, request())  # type: ignore[arg-type]
        self.assertFalse(result.succeeded)
        self.assertIn("Feedback speed", result.failure or "")
        self.assertTrue(controller.restored)
        self.assertFalse(controller.master)

    def test_displacement_guard_trips_during_ramp_and_restores(self) -> None:
        controller = FakeTorqueController()
        controller.position_step_per_nonzero_command = 60.0
        result = execute_guarded_torque(controller, request())  # type: ignore[arg-type]

        self.assertFalse(result.succeeded)
        self.assertIn("Feedback displacement", result.failure or "")
        self.assertTrue(controller.restored)
        self.assertEqual(controller.commands[0], 0)
        self.assertFalse(controller.master)

    def test_user_stop_during_hold_uses_immediate_cleanup(self) -> None:
        controller = FakeTorqueController()
        stop = threading.Event()

        def stop_on_hold(sample: TorqueTestSample) -> None:
            if sample.phase == "holding":
                stop.set()

        result = execute_guarded_torque(
            controller,
            request(hold_seconds=0.2),
            stop_event=stop,
            on_sample=stop_on_hold,
        )  # type: ignore[arg-type]

        self.assertTrue(result.stopped_by_user)
        self.assertFalse(result.hold_completed)
        self.assertFalse(result.normal_unload_completed)
        self.assertEqual(controller.commands[0], 0)
        self.assertFalse(controller.enabled[0])
        self.assertFalse(controller.master)

    def test_pre_set_user_stop_does_not_write(self) -> None:
        controller = FakeTorqueController()
        stop = threading.Event()
        stop.set()
        result = execute_guarded_torque(
            controller,
            request(),  # type: ignore[arg-type]
            stop_event=stop,
        )
        self.assertTrue(result.stopped_by_user)
        self.assertEqual(controller.write_count, 0)

    def test_vertical_axis_requires_explicit_permission(self) -> None:
        with self.assertRaises(SafetyError):
            request(axis=2)
        allowed = request(axis=2, allow_vertical_axis=True)
        self.assertEqual(allowed.axis, 2)

    def test_hold_and_profile_durations_have_independent_limits(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "hold_seconds"):
            request(hold_seconds=0.05)
        with self.assertRaisesRegex(ConfigurationError, "ramp would take"):
            request(
                target_per_mille=1000,
                max_actual_per_mille=1000,
                ramp_per_mille_per_second=1.0,
            )


if __name__ == "__main__":
    unittest.main()
