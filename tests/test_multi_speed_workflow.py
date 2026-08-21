from __future__ import annotations

import unittest

from nidata_collector.ui.multi_speed_workflow import (
    InitialRampConfig,
    MIN_STAGE_WARMUP_S,
    MultiSpeedWorkflowConfig,
    MultiSpeedWorkflowRun,
    ThermalStageConfig,
    ThermalTrendTracker,
    build_final_ramp_speeds,
    build_initial_ramp_speeds,
    validate_multi_speed_workflow_config,
)


class ThermalTrendTrackerTests(unittest.TestCase):
    def test_linear_regression_reports_rate_per_minute(self) -> None:
        tracker = ThermalTrendTracker(60.0)
        for second in range(61):
            tracker.append(float(second), 20.0 + 0.002 * second)

        snapshot = tracker.snapshot(60.0)

        self.assertAlmostEqual(snapshot.slope_deg_c_per_min or 0.0, 0.12, places=6)
        self.assertAlmostEqual(snapshot.temperature_deg_c or 0.0, 20.12, places=6)

    def test_incomplete_window_has_no_rate(self) -> None:
        tracker = ThermalTrendTracker(60.0)
        for second in range(30):
            tracker.append(float(second), 20.0)

        snapshot = tracker.snapshot(29.0)

        self.assertIsNone(snapshot.slope_deg_c_per_min)


class MultiSpeedWorkflowRunTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = MultiSpeedWorkflowConfig(
            stages=(
                ThermalStageConfig(1000, MIN_STAGE_WARMUP_S),
                ThermalStageConfig(2000, MIN_STAGE_WARMUP_S),
            ),
            temperature_channel="COM9/ntc1",
            thermal_window_s=60.0,
            max_abs_slope_deg_c_per_min=0.15,
            capture_duration_s=60.0,
            speed_tolerance_rpm=20.0,
            speed_stable_s=0.0,
            speed_feedback_stale_s=5.0,
            temperature_stale_s=2.0,
            initial_ramp=InitialRampConfig(start_rpm=1000, step_rpm=500, hold_s=10.0),
        )

    def _append_stable_temperature(self, run, start: int, end: int, value_for_second) -> None:
        target_rpm = run.current_stage.target_rpm
        for second in range(start, end + 1):
            run.update_speed(float(second), float(target_rpm), valid=True)
            run.append_temperature(float(second), float(value_for_second(second)))

    def test_stage_waits_for_manual_capture_then_advances_after_save(self) -> None:
        run = MultiSpeedWorkflowRun(
            self.config,
            max_allowed_rpm=24000,
            started_at_monotonic=0.0,
        )
        run.mark_stage_command_sent(0.0)
        event = run.update_speed(0.0, 1000.0, valid=True)
        self.assertEqual(event.kind if event else None, "warmup_started")

        self._append_stable_temperature(run, 120, 180, lambda second: 20.0 + second * 0.001)
        event = run.update(180.0)
        self.assertEqual(event.kind if event else None, "thermal_balanced")
        self.assertEqual(run.status, "ready_to_capture")

        self.assertIsNone(run.update(181.0))
        self.assertEqual(run.status, "ready_to_capture")

        context = run.begin_capture(181.0)
        self.assertEqual(context["stage_index"], 1)
        run.begin_saving()
        event = run.complete_capture(241.0, "tags/tag_0001")
        self.assertEqual(event.kind, "set_speed")
        self.assertEqual(run.current_stage.target_rpm, 2000)
        self.assertEqual(run.status, "waiting_for_speed")

    def test_last_completed_capture_runs_controlled_final_ramp(self) -> None:
        config = MultiSpeedWorkflowConfig(
            stages=(ThermalStageConfig(1000, MIN_STAGE_WARMUP_S),),
            temperature_channel="COM9/ntc1",
            speed_stable_s=0.0,
            initial_ramp=InitialRampConfig(start_rpm=1000, step_rpm=500, hold_s=10.0),
        )
        run = MultiSpeedWorkflowRun(
            config,
            max_allowed_rpm=24000,
            started_at_monotonic=0.0,
        )
        run.mark_stage_command_sent(0.0)
        run.update_speed(0.0, 1000.0, valid=True)
        self._append_stable_temperature(run, 120, 180, lambda _second: 20.0)
        run.update(180.0)
        run.begin_capture(180.0)
        run.begin_saving()

        event = run.complete_capture(240.0, "tags/tag_0001")

        self.assertEqual(event.kind, "set_final_ramp_speed")
        self.assertEqual(event.target_rpm, 500)
        self.assertEqual(run.status, "final_ramp")
        run.mark_final_ramp_command_sent(240.0)
        event = run.update(260.0)
        self.assertEqual(event.kind if event else None, "retry_final_ramp_speed")
        run.mark_final_ramp_command_sent(260.0)
        run.update_speed(261.0, 500.0, valid=True)
        run.update_speed(270.9, 500.0, valid=True)

        event = run.update(271.0)

        self.assertEqual(event.kind if event else None, "complete")
        self.assertEqual(run.status, "completed")

    def test_temperature_rate_over_limit_is_not_balanced(self) -> None:
        run = MultiSpeedWorkflowRun(
            self.config,
            max_allowed_rpm=24000,
            started_at_monotonic=0.0,
        )
        run.mark_stage_command_sent(0.0)
        run.update_speed(0.0, 1000.0, valid=True)
        self._append_stable_temperature(run, 120, 180, lambda second: 20.0 + second * 0.01)

        event = run.update(180.0)

        self.assertIsNone(event)
        self.assertEqual(run.status, "evaluating_balance")

    def test_fast_cooling_is_not_treated_as_thermal_balance(self) -> None:
        run = MultiSpeedWorkflowRun(
            self.config,
            max_allowed_rpm=24000,
            started_at_monotonic=0.0,
        )
        run.mark_stage_command_sent(0.0)
        run.update_speed(0.0, 1000.0, valid=True)
        self._append_stable_temperature(run, 120, 180, lambda second: 25.0 - second * 0.01)

        event = run.update(180.0)

        self.assertIsNone(event)
        self.assertEqual(run.status, "evaluating_balance")

    def test_invalid_speed_feedback_does_not_start_warmup(self) -> None:
        run = MultiSpeedWorkflowRun(
            self.config,
            max_allowed_rpm=24000,
            started_at_monotonic=0.0,
        )
        run.mark_stage_command_sent(0.0)

        event = run.update_speed(10.0, 1000.0, valid=False)

        self.assertIsNone(event)
        self.assertEqual(run.status, "waiting_for_speed")
        self.assertEqual(run.snapshot(200.0).warmup_elapsed_s, 0.0)

    def test_speed_departure_clears_ready_state_and_temperature_window(self) -> None:
        run = MultiSpeedWorkflowRun(
            self.config,
            max_allowed_rpm=24000,
            started_at_monotonic=0.0,
        )
        run.mark_stage_command_sent(0.0)
        run.update_speed(0.0, 1000.0, valid=True)
        self._append_stable_temperature(run, 120, 180, lambda _second: 20.0)
        run.update(180.0)

        event = run.update_speed(181.0, 900.0, valid=True)

        self.assertEqual(event.kind if event else None, "thermal_unstable")
        self.assertEqual(run.status, "evaluating_balance")
        self.assertIsNone(run.snapshot(181.0).slope_deg_c_per_min)

    def test_initial_ramp_reaches_target_without_overshoot(self) -> None:
        config = MultiSpeedWorkflowConfig(
            stages=(ThermalStageConfig(3200, MIN_STAGE_WARMUP_S),),
            temperature_channel="COM9/ntc1",
            initial_ramp=InitialRampConfig(start_rpm=500, step_rpm=500, hold_s=10.0),
        )

        speeds = build_initial_ramp_speeds(config)

        self.assertEqual(speeds, [500, 1000, 1500, 2000, 2500, 3000, 3200])
        self.assertLessEqual(max(speeds), 3200)

    def test_initial_ramp_to_6800_uses_intermediate_targets_then_exact_final(self) -> None:
        config = MultiSpeedWorkflowConfig(
            stages=(ThermalStageConfig(6800, MIN_STAGE_WARMUP_S),),
            temperature_channel="COM9/ntc1",
            initial_ramp=InitialRampConfig(start_rpm=500, step_rpm=500, hold_s=5.0),
        )

        speeds = build_initial_ramp_speeds(config)

        self.assertEqual(speeds, list(range(500, 6501, 500)) + [6800])

    def test_stage_feedback_is_ignored_until_command_success_is_marked(self) -> None:
        run = MultiSpeedWorkflowRun(
            self.config,
            max_allowed_rpm=24000,
            started_at_monotonic=0.0,
        )

        self.assertIsNone(run.update_speed(0.0, 1000.0, valid=True))
        self.assertEqual(run.status, "waiting_for_speed")
        run.mark_stage_command_sent(1.0)

        event = run.update_speed(1.0, 1000.0, valid=True)

        self.assertEqual(event.kind if event else None, "warmup_started")

    def test_speed_reach_timeout_retries_then_recovers(self) -> None:
        config = MultiSpeedWorkflowConfig(
            stages=(ThermalStageConfig(6800, MIN_STAGE_WARMUP_S),),
            temperature_channel="COM9/ntc1",
            speed_reach_timeout_s=20.0,
            speed_command_max_retries=2,
            initial_ramp=InitialRampConfig(start_rpm=500, step_rpm=500, hold_s=5.0),
        )
        run = MultiSpeedWorkflowRun(
            config,
            max_allowed_rpm=24000,
            started_at_monotonic=0.0,
        )
        run.mark_initial_ramp_command_sent(0.0)

        event = run.update(20.0)

        self.assertEqual(event.kind if event else None, "retry_initial_ramp_speed")
        self.assertEqual(event.target_rpm if event else None, 500)
        run.mark_initial_ramp_command_sent(20.0)
        run.update_speed(21.0, 500.0, valid=True)
        event = run.update(26.0)
        self.assertEqual(event.kind if event else None, "set_initial_ramp_speed")
        self.assertEqual(run.current_initial_ramp_target_rpm, 1000)

    def test_speed_reach_failure_after_configured_retries(self) -> None:
        config = MultiSpeedWorkflowConfig(
            stages=(ThermalStageConfig(6800, MIN_STAGE_WARMUP_S),),
            temperature_channel="COM9/ntc1",
            speed_reach_timeout_s=20.0,
            speed_command_max_retries=2,
            initial_ramp=InitialRampConfig(start_rpm=500, step_rpm=500, hold_s=5.0),
        )
        run = MultiSpeedWorkflowRun(
            config,
            max_allowed_rpm=24000,
            started_at_monotonic=0.0,
        )
        run.mark_initial_ramp_command_sent(0.0)
        self.assertEqual(run.update(20.0).kind, "retry_initial_ramp_speed")
        run.mark_initial_ramp_command_sent(20.0)
        self.assertEqual(run.update(40.0).kind, "retry_initial_ramp_speed")
        run.mark_initial_ramp_command_sent(40.0)

        event = run.update(60.0)

        self.assertEqual(event.kind if event else None, "speed_reach_failed")
        self.assertEqual(run.status, "failed")
        self.assertIn("3 command attempts", run.speed_failure_reason or "")

    def test_final_ramp_descends_to_500_in_500_rpm_steps(self) -> None:
        config = MultiSpeedWorkflowConfig()

        speeds = build_final_ramp_speeds(config)

        self.assertEqual(speeds, list(range(8500, 499, -500)))

    def test_default_stages_cover_3000_to_9000_in_500_rpm_steps(self) -> None:
        config = MultiSpeedWorkflowConfig()

        self.assertEqual(
            [stage.target_rpm for stage in config.stages],
            list(range(3000, 9001, 500)),
        )
        self.assertEqual(config.stages[0].min_warmup_s, 360.0)
        self.assertTrue(all(stage.min_warmup_s == 120.0 for stage in config.stages[1:]))
        self.assertEqual(config.initial_ramp.hold_s, 5.0)

    def test_warmup_starts_only_after_final_initial_ramp_target(self) -> None:
        config = MultiSpeedWorkflowConfig(
            stages=(ThermalStageConfig(3000, MIN_STAGE_WARMUP_S),),
            temperature_channel="COM9/ntc1",
            speed_stable_s=0.0,
            initial_ramp=InitialRampConfig(start_rpm=500, step_rpm=500, hold_s=5.0),
        )
        run = MultiSpeedWorkflowRun(
            config,
            max_allowed_rpm=24000,
            started_at_monotonic=0.0,
        )
        expected = [500, 1000, 1500, 2000, 2500, 3000]
        now = 0.0
        for index, target in enumerate(expected):
            self.assertEqual(run.current_initial_ramp_target_rpm, target)
            run.mark_initial_ramp_command_sent(now)
            self.assertIsNone(run.update(now + 10.0))
            reached_at = now + 11.0
            event = run.update_speed(reached_at, float(target), valid=True)
            if index + 1 < len(expected):
                self.assertEqual(run.status, "initial_ramp")
                self.assertTrue(run.snapshot(reached_at).ramp_speed_reached)
                self.assertIsNone(run.update(reached_at + 4.9))
                run.update_speed(reached_at + 4.9, float(target), valid=True)
                now = reached_at + 5.0
                event = run.update(now)
                self.assertEqual(event.kind if event else None, "set_initial_ramp_speed")
            else:
                self.assertEqual(event.kind if event else None, "initial_ramp_complete")
                now = reached_at

        self.assertEqual(run.status, "waiting_for_speed")
        self.assertEqual(run.snapshot(now).warmup_elapsed_s, 0.0)
        event = run.update_speed(now + 0.1, 3000.0, valid=True)
        self.assertEqual(event.kind if event else None, "warmup_started")

    def test_initial_ramp_hold_restarts_after_speed_leaves_tolerance(self) -> None:
        config = MultiSpeedWorkflowConfig(
            stages=(ThermalStageConfig(1000, MIN_STAGE_WARMUP_S),),
            temperature_channel="COM9/ntc1",
            speed_tolerance_rpm=20.0,
            initial_ramp=InitialRampConfig(start_rpm=500, step_rpm=500, hold_s=5.0),
        )
        run = MultiSpeedWorkflowRun(
            config,
            max_allowed_rpm=24000,
            started_at_monotonic=0.0,
        )
        run.mark_initial_ramp_command_sent(0.0)
        run.update_speed(1.0, 500.0, valid=True)
        run.update_speed(4.0, 450.0, valid=True)

        self.assertFalse(run.snapshot(4.0).ramp_speed_reached)
        self.assertIsNone(run.update(20.0))

        run.update_speed(21.0, 500.0, valid=True)
        run.update_speed(25.9, 500.0, valid=True)
        event = run.update(26.0)

        self.assertEqual(event.kind if event else None, "set_initial_ramp_speed")
        self.assertEqual(run.current_initial_ramp_target_rpm, 1000)

    def test_intermittent_invalid_speed_reads_do_not_reset_warmup_or_trend(self) -> None:
        config = MultiSpeedWorkflowConfig(
            stages=(ThermalStageConfig(1000, MIN_STAGE_WARMUP_S),),
            temperature_channel="COM9/ntc1",
            speed_stable_s=5.0,
            speed_feedback_stale_s=5.0,
            temperature_stale_s=2.0,
            initial_ramp=InitialRampConfig(start_rpm=1000, step_rpm=500, hold_s=10.0),
        )
        run = MultiSpeedWorkflowRun(
            config,
            max_allowed_rpm=24000,
            started_at_monotonic=0.0,
        )
        run.mark_stage_command_sent(0.0)
        warmup_started = False
        for second in range(186):
            valid = second % 4 != 3
            event = run.update_speed(float(second), 1000.0, valid=valid)
            if event is not None and event.kind == "warmup_started":
                warmup_started = True
            if second >= 125:
                run.append_temperature(float(second), 20.0)
            run.update(float(second))

        event = run.update(185.0)

        self.assertTrue(warmup_started)
        self.assertTrue(run.thermal_balance_qualified)
        self.assertEqual(run.status, "ready_to_capture")
        self.assertIsNone(event)

    def test_first_balance_qualification_stays_latched_when_rate_rises(self) -> None:
        run = MultiSpeedWorkflowRun(
            self.config,
            max_allowed_rpm=24000,
            started_at_monotonic=0.0,
        )
        run.mark_stage_command_sent(0.0)
        run.update_speed(0.0, 1000.0, valid=True)
        self._append_stable_temperature(run, 120, 180, lambda _second: 20.0)
        run.update(180.0)
        for second in range(181, 242):
            run.update_speed(float(second), 1000.0, valid=True)
            run.append_temperature(float(second), 20.0 + (second - 180) * 0.01)
            run.update(float(second))

        snapshot = run.snapshot(241.0)
        context = run.begin_capture(241.0)

        self.assertTrue(snapshot.thermal_balance_qualified)
        self.assertGreater(abs(snapshot.slope_deg_c_per_min or 0.0), 0.15)
        self.assertFalse(context["capture_within_balance_limit"])

    def test_stale_speed_feedback_temporarily_disables_but_keeps_qualification(self) -> None:
        run = MultiSpeedWorkflowRun(
            self.config,
            max_allowed_rpm=24000,
            started_at_monotonic=0.0,
        )
        run.mark_stage_command_sent(0.0)
        run.update_speed(0.0, 1000.0, valid=True)
        self._append_stable_temperature(run, 120, 180, lambda _second: 20.0)
        run.update(180.0)

        run.update(186.0)

        self.assertTrue(run.thermal_balance_qualified)
        self.assertEqual(run.status, "qualified_waiting_for_speed")

    def test_minimum_warmup_validation(self) -> None:
        config = MultiSpeedWorkflowConfig(
            stages=(ThermalStageConfig(1000, MIN_STAGE_WARMUP_S - 1.0),),
            temperature_channel="COM9/ntc1",
        )
        with self.assertRaisesRegex(ValueError, "at least 2 minutes"):
            validate_multi_speed_workflow_config(
                config,
                max_allowed_rpm=24000,
                require_temperature_channel=True,
            )

    def test_duplicate_stage_targets_are_rejected(self) -> None:
        config = MultiSpeedWorkflowConfig(
            stages=(
                ThermalStageConfig(6800, MIN_STAGE_WARMUP_S),
                ThermalStageConfig(6800, MIN_STAGE_WARMUP_S),
            ),
            temperature_channel="COM9/ntc1",
        )

        with self.assertRaisesRegex(ValueError, "duplicates stage 1"):
            validate_multi_speed_workflow_config(
                config,
                max_allowed_rpm=24000,
                require_temperature_channel=True,
            )


if __name__ == "__main__":
    unittest.main()
