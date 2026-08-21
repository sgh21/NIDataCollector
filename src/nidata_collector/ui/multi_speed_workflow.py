from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any

import numpy as np


MIN_STAGE_WARMUP_S = 120.0
FINAL_RAMP_STEP_RPM = 500


@dataclass(frozen=True)
class ThermalStageConfig:
    target_rpm: int
    min_warmup_s: float = MIN_STAGE_WARMUP_S

    def to_json(self) -> dict[str, int | float]:
        return {
            "target_rpm": self.target_rpm,
            "min_warmup_s": self.min_warmup_s,
        }


@dataclass(frozen=True)
class InitialRampConfig:
    start_rpm: int = 500
    step_rpm: int = 500
    hold_s: float = 5.0

    def to_json(self) -> dict[str, int | float]:
        return {
            "start_rpm": self.start_rpm,
            "step_rpm": self.step_rpm,
            "hold_s": self.hold_s,
        }


@dataclass(frozen=True)
class MultiSpeedWorkflowConfig:
    stages: tuple[ThermalStageConfig, ...] = (
        ThermalStageConfig(target_rpm=3000, min_warmup_s=360.0),
        ThermalStageConfig(target_rpm=3500),
        ThermalStageConfig(target_rpm=4000),
        ThermalStageConfig(target_rpm=4500),
        ThermalStageConfig(target_rpm=5000),
        ThermalStageConfig(target_rpm=5500),
        ThermalStageConfig(target_rpm=6000),
        ThermalStageConfig(target_rpm=6500),
        ThermalStageConfig(target_rpm=7000),
        ThermalStageConfig(target_rpm=7500),
        ThermalStageConfig(target_rpm=8000),
        ThermalStageConfig(target_rpm=8500),
        ThermalStageConfig(target_rpm=9000),
    )
    temperature_channel: str = ""
    thermal_window_s: float = 60.0
    max_abs_slope_deg_c_per_min: float = 0.15
    capture_duration_s: float = 60.0
    speed_tolerance_rpm: float = 50.0
    speed_stable_s: float = 5.0
    speed_feedback_stale_s: float = 5.0
    speed_reach_timeout_s: float = 20.0
    speed_command_max_retries: int = 2
    temperature_stale_s: float = 5.0
    initial_ramp: InitialRampConfig = InitialRampConfig()

    def to_json(self) -> dict[str, Any]:
        return {
            "stages": [stage.to_json() for stage in self.stages],
            "temperature_channel": self.temperature_channel,
            "thermal_window_s": self.thermal_window_s,
            "max_abs_slope_deg_c_per_min": self.max_abs_slope_deg_c_per_min,
            "capture_duration_s": self.capture_duration_s,
            "speed_tolerance_rpm": self.speed_tolerance_rpm,
            "speed_stable_s": self.speed_stable_s,
            "speed_feedback_stale_s": self.speed_feedback_stale_s,
            "speed_reach_timeout_s": self.speed_reach_timeout_s,
            "speed_command_max_retries": self.speed_command_max_retries,
            "temperature_stale_s": self.temperature_stale_s,
            "initial_ramp": self.initial_ramp.to_json(),
            "final_ramp": {
                "step_rpm": FINAL_RAMP_STEP_RPM,
                "hold_s": self.initial_ramp.hold_s,
                "final_target_rpm": FINAL_RAMP_STEP_RPM,
            },
        }


@dataclass(frozen=True)
class ThermalTrendSnapshot:
    temperature_deg_c: float | None
    slope_deg_c_per_min: float | None
    coverage_s: float
    sample_count: int


class ThermalTrendTracker:
    def __init__(self, window_s: float) -> None:
        if window_s <= 0:
            raise ValueError("Thermal trend window must be positive.")
        self.window_s = float(window_s)
        self._samples: deque[tuple[float, float]] = deque()

    def reset(self) -> None:
        self._samples.clear()

    def append(self, timestamp_s: float, temperature_deg_c: float) -> None:
        if not np.isfinite(timestamp_s) or not np.isfinite(temperature_deg_c):
            return
        timestamp = float(timestamp_s)
        if self._samples and timestamp < self._samples[-1][0]:
            self.reset()
        self._samples.append((timestamp, float(temperature_deg_c)))
        self._prune(timestamp)

    def snapshot(self, now_s: float) -> ThermalTrendSnapshot:
        self._prune(float(now_s))
        if not self._samples:
            return ThermalTrendSnapshot(None, None, 0.0, 0)

        latest_temperature = self._samples[-1][1]
        coverage_s = max(0.0, self._samples[-1][0] - self._samples[0][0])
        if len(self._samples) < 2 or coverage_s < self.window_s * 0.98:
            return ThermalTrendSnapshot(
                latest_temperature,
                None,
                coverage_s,
                len(self._samples),
            )

        times = np.asarray([item[0] for item in self._samples], dtype=np.float64)
        temperatures = np.asarray([item[1] for item in self._samples], dtype=np.float64)
        relative_times = times - times[0]
        slope_deg_c_per_s = float(np.polyfit(relative_times, temperatures, 1)[0])
        return ThermalTrendSnapshot(
            latest_temperature,
            slope_deg_c_per_s * 60.0,
            coverage_s,
            len(self._samples),
        )

    @property
    def latest_timestamp_s(self) -> float | None:
        if not self._samples:
            return None
        return self._samples[-1][0]

    def _prune(self, now_s: float) -> None:
        cutoff = now_s - self.window_s
        while len(self._samples) > 1 and self._samples[1][0] <= cutoff:
            self._samples.popleft()


@dataclass(frozen=True)
class MultiSpeedWorkflowEvent:
    kind: str
    stage: ThermalStageConfig | None = None
    target_rpm: int | None = None


@dataclass(frozen=True)
class MultiSpeedWorkflowSnapshot:
    status: str
    stage_index: int
    stage_count: int
    target_rpm: int
    actual_rpm: float | None
    min_warmup_s: float
    warmup_elapsed_s: float
    warmup_remaining_s: float
    temperature_deg_c: float | None
    slope_deg_c_per_min: float | None
    progress_fraction: float
    thermal_balance_qualified: bool
    ramp_step_index: int = 0
    ramp_step_count: int = 0
    ramp_target_rpm: int | None = None
    ramp_remaining_s: float = 0.0
    ramp_speed_reached: bool = False
    speed_command_attempt: int = 0
    speed_command_max_attempts: int = 0
    speed_reach_remaining_s: float = 0.0
    speed_target_reached: bool = False


class MultiSpeedWorkflowRun:
    def __init__(
        self,
        config: MultiSpeedWorkflowConfig,
        *,
        min_allowed_rpm: int = 1,
        max_allowed_rpm: int,
        started_at_monotonic: float,
    ) -> None:
        validate_multi_speed_workflow_config(
            config,
            min_allowed_rpm=min_allowed_rpm,
            max_allowed_rpm=max_allowed_rpm,
            require_temperature_channel=True,
        )
        self.config = config
        self.started_at_monotonic = float(started_at_monotonic)
        self.stage_index = 0
        self.stage_commanded_at_monotonic = float(started_at_monotonic)
        self.speed_in_tolerance_since: float | None = None
        self.warmup_started_at_monotonic: float | None = None
        self.latest_actual_rpm: float | None = None
        self.latest_speed_valid = False
        self.last_valid_actual_rpm: float | None = None
        self.last_valid_speed_at_monotonic: float | None = None
        self.speed_feedback_stale_latched = False
        self.speed_command_sent_at_monotonic: float | None = None
        self.speed_command_attempts = 0
        self.speed_target_reached = False
        self.speed_failure_reason: str | None = None
        self.thermal_balance_qualified = False
        self.capture_started_at_monotonic: float | None = None
        self.capture_context: dict[str, Any] | None = None
        self.trend = ThermalTrendTracker(config.thermal_window_s)
        self.initial_ramp_speeds = build_initial_ramp_speeds(config)
        self.initial_ramp_index = 0
        self.initial_ramp_hold_started_at_monotonic: float | None = None
        self._initial_ramp_records = [
            {
                "step_index": index + 1,
                "target_rpm": target_rpm,
                "hold_s": 0.0 if index + 1 == len(self.initial_ramp_speeds) else config.initial_ramp.hold_s,
                "is_final_target": index + 1 == len(self.initial_ramp_speeds),
                "status": "pending",
                "command_attempts": 0,
            }
            for index, target_rpm in enumerate(self.initial_ramp_speeds)
        ]
        self.final_ramp_speeds = build_final_ramp_speeds(config)
        self.final_ramp_index = 0
        self.final_ramp_hold_started_at_monotonic: float | None = None
        self._final_ramp_records = [
            {
                "step_index": index + 1,
                "target_rpm": target_rpm,
                "hold_s": config.initial_ramp.hold_s,
                "is_final_target": index + 1 == len(self.final_ramp_speeds),
                "status": "pending",
                "command_attempts": 0,
            }
            for index, target_rpm in enumerate(self.final_ramp_speeds)
        ]
        self._stage_records = [
            {
                "stage_index": index + 1,
                "target_rpm": stage.target_rpm,
                "min_warmup_s": stage.min_warmup_s,
                "status": "pending",
                "command_attempts": 0,
            }
            for index, stage in enumerate(config.stages)
        ]
        if len(self.initial_ramp_speeds) > 1:
            self.status = "initial_ramp"
        else:
            self._initial_ramp_records[0]["status"] = "not_required"
            self.status = "waiting_for_speed"
            self._start_current_stage(self.started_at_monotonic)

    @property
    def current_stage(self) -> ThermalStageConfig:
        return self.config.stages[self.stage_index]

    @property
    def current_stage_record(self) -> dict[str, Any]:
        return self._stage_records[self.stage_index]

    @property
    def current_initial_ramp_target_rpm(self) -> int:
        return self.initial_ramp_speeds[self.initial_ramp_index]

    @property
    def current_initial_ramp_is_final(self) -> bool:
        return self.initial_ramp_index + 1 >= len(self.initial_ramp_speeds)

    @property
    def current_final_ramp_target_rpm(self) -> int:
        return self.final_ramp_speeds[self.final_ramp_index]

    @property
    def current_final_ramp_is_last(self) -> bool:
        return self.final_ramp_index + 1 >= len(self.final_ramp_speeds)

    def mark_initial_ramp_command_sent(self, now_monotonic: float) -> None:
        if self.status != "initial_ramp":
            return
        now = float(now_monotonic)
        record = self._initial_ramp_records[self.initial_ramp_index]
        self._mark_speed_command_sent(record, now, status="commanded")
        self.initial_ramp_hold_started_at_monotonic = None

    def mark_final_ramp_command_sent(self, now_monotonic: float) -> None:
        if self.status != "final_ramp":
            return
        now = float(now_monotonic)
        record = self._final_ramp_records[self.final_ramp_index]
        self._mark_speed_command_sent(record, now, status="commanded")
        self.final_ramp_hold_started_at_monotonic = None

    def mark_stage_command_sent(self, now_monotonic: float) -> None:
        if self.status != "waiting_for_speed" or self.warmup_started_at_monotonic is not None:
            return
        self._mark_speed_command_sent(
            self.current_stage_record,
            float(now_monotonic),
            status="waiting_for_speed",
        )

    def update_speed(
        self,
        now_monotonic: float,
        actual_rpm: float,
        *,
        valid: bool,
    ) -> MultiSpeedWorkflowEvent | None:
        if self.status in {"completed", "failed", "emergency_stopped"}:
            return None
        self.latest_actual_rpm = float(actual_rpm)
        self.latest_speed_valid = bool(valid)
        now = float(now_monotonic)
        if not valid:
            return None

        self.last_valid_actual_rpm = float(actual_rpm)
        self.last_valid_speed_at_monotonic = now
        self.speed_feedback_stale_latched = False
        if self.status == "initial_ramp":
            record = self._initial_ramp_records[self.initial_ramp_index]
            if record["status"] not in {"commanded", "holding"}:
                return None
            if (
                abs(actual_rpm - self.current_initial_ramp_target_rpm)
                > self.config.speed_tolerance_rpm
            ):
                self._reset_initial_ramp_hold()
                return None
            self.speed_target_reached = True
            if self.initial_ramp_hold_started_at_monotonic is None:
                self.initial_ramp_hold_started_at_monotonic = now
                record.update(
                    {
                        "status": "holding",
                        "speed_reached_time_s": self._run_time_s(now),
                    }
                )
            if self.current_initial_ramp_is_final:
                record.update(
                    {
                        "status": "completed",
                        "completed_time_s": self._run_time_s(now),
                    }
                )
                self._start_current_stage(now)
                self._inherit_current_stage_speed_command(now)
                return MultiSpeedWorkflowEvent("initial_ramp_complete", self.current_stage)
            return None
        if self.status == "final_ramp":
            record = self._final_ramp_records[self.final_ramp_index]
            if record["status"] not in {"commanded", "holding"}:
                return None
            if (
                abs(actual_rpm - self.current_final_ramp_target_rpm)
                > self.config.speed_tolerance_rpm
            ):
                self._reset_final_ramp_hold()
                return None
            self.speed_target_reached = True
            if self.final_ramp_hold_started_at_monotonic is None:
                self.final_ramp_hold_started_at_monotonic = now
                record.update(
                    {
                        "status": "holding",
                        "speed_reached_time_s": self._run_time_s(now),
                    }
                )
            return None
        if self.status in {"capturing", "saving"}:
            return None
        if (
            self.status == "waiting_for_speed"
            and self.warmup_started_at_monotonic is None
            and self.speed_command_attempts == 0
        ):
            return None

        if not self._last_valid_speed_is_in_tolerance():
            self.speed_in_tolerance_since = None
            self.trend.reset()
            qualification_was_lost = self.thermal_balance_qualified
            self.thermal_balance_qualified = False
            if self.warmup_started_at_monotonic is None:
                self.status = "waiting_for_speed"
            else:
                self.status = "evaluating_balance"
                self.current_stage_record["status"] = "evaluating_balance"
            if qualification_was_lost:
                return MultiSpeedWorkflowEvent("thermal_unstable", self.current_stage)
            return None

        self.speed_target_reached = True
        if self.speed_in_tolerance_since is None:
            self.speed_in_tolerance_since = now
        if self.warmup_started_at_monotonic is not None:
            return None
        if now - self.speed_in_tolerance_since < self.config.speed_stable_s:
            return None

        self.warmup_started_at_monotonic = now
        self.status = "warming"
        self.current_stage_record.update(
            {
                "status": "warming",
                "warmup_started_time_s": self._run_time_s(now),
            }
        )
        return MultiSpeedWorkflowEvent("warmup_started", self.current_stage)

    def append_temperature(self, timestamp_monotonic: float, temperature_deg_c: float) -> None:
        if self.status in {"completed", "failed", "emergency_stopped"}:
            return
        if self.status == "initial_ramp":
            return
        if not self._speed_feedback_is_fresh(timestamp_monotonic):
            return
        if not self._last_valid_speed_is_in_tolerance():
            return
        self.trend.append(timestamp_monotonic, temperature_deg_c)

    def update(self, now_monotonic: float) -> MultiSpeedWorkflowEvent | None:
        if self.status in {
            "completed",
            "failed",
            "emergency_stopped",
            "capturing",
            "saving",
        }:
            return None
        now = float(now_monotonic)
        speed_timeout_event = self._speed_reach_timeout_event(now)
        if speed_timeout_event is not None:
            return speed_timeout_event
        if self.status == "initial_ramp":
            if self.initial_ramp_hold_started_at_monotonic is None:
                return None
            if not self._speed_feedback_is_fresh(now):
                self._reset_initial_ramp_hold()
                return None
            elapsed = max(0.0, now - self.initial_ramp_hold_started_at_monotonic)
            if elapsed < self.config.initial_ramp.hold_s:
                return None
            self._initial_ramp_records[self.initial_ramp_index].update(
                {
                    "status": "completed",
                    "completed_time_s": self._run_time_s(now),
                }
            )
            self.initial_ramp_index += 1
            self.initial_ramp_hold_started_at_monotonic = None
            self._reset_speed_command_tracking()
            return MultiSpeedWorkflowEvent(
                "set_initial_ramp_speed",
                target_rpm=self.current_initial_ramp_target_rpm,
            )
        if self.status == "final_ramp":
            if self.final_ramp_hold_started_at_monotonic is None:
                return None
            if not self._speed_feedback_is_fresh(now):
                self._reset_final_ramp_hold()
                return None
            elapsed = max(0.0, now - self.final_ramp_hold_started_at_monotonic)
            if elapsed < self.config.initial_ramp.hold_s:
                return None
            self._final_ramp_records[self.final_ramp_index].update(
                {
                    "status": "completed",
                    "completed_time_s": self._run_time_s(now),
                }
            )
            if self.current_final_ramp_is_last:
                self.status = "completed"
                return MultiSpeedWorkflowEvent("complete")
            self.final_ramp_index += 1
            self.final_ramp_hold_started_at_monotonic = None
            self._reset_speed_command_tracking()
            return MultiSpeedWorkflowEvent(
                "set_final_ramp_speed",
                target_rpm=self.current_final_ramp_target_rpm,
            )

        speed_feedback_is_fresh = self._speed_feedback_is_fresh(now)
        speed_is_stable = self._speed_is_stable_at_target(now)
        if not speed_feedback_is_fresh:
            if not self.speed_feedback_stale_latched:
                self.speed_feedback_stale_latched = True
                self.speed_in_tolerance_since = None
                self.trend.reset()
            if self.thermal_balance_qualified:
                self.status = "qualified_waiting_for_speed"
                self.current_stage_record["status"] = "qualified_waiting_for_speed"
            else:
                self.status = "waiting_for_speed"
            return None

        if self.warmup_started_at_monotonic is None:
            self.status = "waiting_for_speed"
            return None

        elapsed = max(0.0, now - self.warmup_started_at_monotonic)
        if elapsed < self.current_stage.min_warmup_s:
            self.status = "warming"
            self.current_stage_record["status"] = "warming"
            return None

        trend = self.trend.snapshot(now)
        temperature_is_fresh = (
            self.trend.latest_timestamp_s is not None
            and now - self.trend.latest_timestamp_s <= self.config.temperature_stale_s
        )
        if self.thermal_balance_qualified:
            if speed_is_stable and temperature_is_fresh:
                restored = self.status != "ready_to_capture"
                self.status = "ready_to_capture"
                self.current_stage_record["status"] = "ready_to_capture"
                if restored:
                    return MultiSpeedWorkflowEvent("capture_ready_restored", self.current_stage)
            else:
                self.status = "qualified_waiting_for_speed"
                self.current_stage_record["status"] = "qualified_waiting_for_speed"
            return None

        is_balanced = (
            speed_is_stable
            and temperature_is_fresh
            and trend.slope_deg_c_per_min is not None
            and abs(trend.slope_deg_c_per_min)
            <= self.config.max_abs_slope_deg_c_per_min
        )
        if is_balanced:
            self.thermal_balance_qualified = True
            self.status = "ready_to_capture"
            self.current_stage_record.update(
                {
                    "status": "ready_to_capture",
                    "thermal_balance_time_s": self._run_time_s(now),
                    "warmup_elapsed_s_at_balance": elapsed,
                    "balance_temperature_deg_c": trend.temperature_deg_c,
                    "balance_slope_deg_c_per_min": trend.slope_deg_c_per_min,
                }
            )
            return MultiSpeedWorkflowEvent("thermal_balanced", self.current_stage)

        self.status = "evaluating_balance"
        self.current_stage_record["status"] = "evaluating_balance"
        return None

    def begin_capture(self, now_monotonic: float) -> dict[str, Any]:
        if self.status != "ready_to_capture":
            raise RuntimeError("The current stage is not thermally balanced.")
        now = float(now_monotonic)
        trend = self.trend.snapshot(now)
        warmup_elapsed = self._warmup_elapsed_s(now)
        capture_within_balance_limit = (
            trend.slope_deg_c_per_min is not None
            and abs(trend.slope_deg_c_per_min)
            <= self.config.max_abs_slope_deg_c_per_min
        )
        self.status = "capturing"
        self.capture_started_at_monotonic = now
        self.capture_context = {
            "workflow": "multi_speed_thermal_balance",
            "stage_index": self.stage_index + 1,
            "stage_count": len(self.config.stages),
            "target_rpm": self.current_stage.target_rpm,
            "actual_rpm": self.latest_actual_rpm,
            "min_warmup_s": self.current_stage.min_warmup_s,
            "actual_warmup_s": warmup_elapsed,
            "temperature_channel": self.config.temperature_channel,
            "first_balance_temperature_deg_c": self.current_stage_record.get(
                "balance_temperature_deg_c"
            ),
            "first_balance_slope_deg_c_per_min": self.current_stage_record.get(
                "balance_slope_deg_c_per_min"
            ),
            "capture_temperature_deg_c": trend.temperature_deg_c,
            "capture_slope_deg_c_per_min": trend.slope_deg_c_per_min,
            "capture_within_balance_limit": capture_within_balance_limit,
            "max_abs_slope_deg_c_per_min": self.config.max_abs_slope_deg_c_per_min,
            "thermal_window_s": self.config.thermal_window_s,
        }
        self.current_stage_record.update(
            {
                "status": "capturing",
                "capture_started_time_s": self._run_time_s(now),
                "capture_context": dict(self.capture_context),
            }
        )
        return dict(self.capture_context)

    def begin_saving(self) -> None:
        if self.status != "capturing":
            return
        self.status = "saving"
        self.current_stage_record["status"] = "saving"

    def complete_capture(
        self,
        now_monotonic: float,
        tag_dir: str,
    ) -> MultiSpeedWorkflowEvent:
        if self.status not in {"capturing", "saving"}:
            raise RuntimeError("No stage capture is awaiting completion.")
        now = float(now_monotonic)
        self.current_stage_record.update(
            {
                "status": "completed",
                "capture_completed_time_s": self._run_time_s(now),
                "tag_dir": tag_dir,
            }
        )
        self.capture_started_at_monotonic = None
        self.capture_context = None
        if self.stage_index + 1 >= len(self.config.stages):
            if not self.final_ramp_speeds:
                self.status = "completed"
                return MultiSpeedWorkflowEvent("complete")
            self.status = "final_ramp"
            self.final_ramp_index = 0
            self.final_ramp_hold_started_at_monotonic = None
            self._reset_speed_command_tracking()
            return MultiSpeedWorkflowEvent(
                "set_final_ramp_speed",
                target_rpm=self.current_final_ramp_target_rpm,
            )

        self.stage_index += 1
        self._start_current_stage(now)
        return MultiSpeedWorkflowEvent("set_speed", self.current_stage)

    def fail(self) -> None:
        if self.status not in {"completed", "emergency_stopped"}:
            if self.status == "initial_ramp":
                self._initial_ramp_records[self.initial_ramp_index]["status"] = "failed"
            elif self.status == "final_ramp":
                self._final_ramp_records[self.final_ramp_index]["status"] = "failed"
            else:
                self.current_stage_record["status"] = "failed"
            self.status = "failed"

    def emergency_stop(self) -> None:
        if self.status != "completed":
            if self.status == "initial_ramp":
                self._initial_ramp_records[self.initial_ramp_index]["status"] = (
                    "emergency_stopped"
                )
            elif self.status == "final_ramp":
                self._final_ramp_records[self.final_ramp_index]["status"] = (
                    "emergency_stopped"
                )
            else:
                self.current_stage_record["status"] = "emergency_stopped"
            self.status = "emergency_stopped"

    def snapshot(self, now_monotonic: float) -> MultiSpeedWorkflowSnapshot:
        now = float(now_monotonic)
        trend = self.trend.snapshot(now)
        elapsed = self._warmup_elapsed_s(now)
        remaining = max(0.0, self.current_stage.min_warmup_s - elapsed)
        completed = sum(1 for record in self._stage_records if record["status"] == "completed")
        stage_progress = min(1.0, elapsed / self.current_stage.min_warmup_s)
        progress = min(1.0, (completed + stage_progress) / len(self.config.stages))
        ramp_remaining = 0.0
        ramp_target = None
        ramp_step_index = 0
        ramp_step_count = len(self.initial_ramp_speeds)
        ramp_speed_reached = False
        if self.status == "initial_ramp":
            ramp_target = self.current_initial_ramp_target_rpm
            ramp_step_index = self.initial_ramp_index + 1
            ramp_speed_reached = self.initial_ramp_hold_started_at_monotonic is not None
            if ramp_speed_reached and not self.current_initial_ramp_is_final:
                ramp_remaining = max(
                    0.0,
                    self.config.initial_ramp.hold_s
                    - (now - self.initial_ramp_hold_started_at_monotonic),
                )
        elif self.status == "final_ramp":
            ramp_target = self.current_final_ramp_target_rpm
            ramp_step_index = self.final_ramp_index + 1
            ramp_step_count = len(self.final_ramp_speeds)
            ramp_speed_reached = self.final_ramp_hold_started_at_monotonic is not None
            if ramp_speed_reached:
                ramp_remaining = max(
                    0.0,
                    self.config.initial_ramp.hold_s
                    - (now - self.final_ramp_hold_started_at_monotonic),
                )
        speed_reach_remaining = 0.0
        if (
            not self.speed_target_reached
            and self.speed_command_sent_at_monotonic is not None
        ):
            speed_reach_remaining = max(
                0.0,
                self.config.speed_reach_timeout_s
                - (now - self.speed_command_sent_at_monotonic),
            )
        return MultiSpeedWorkflowSnapshot(
            status=self.status,
            stage_index=self.stage_index + 1,
            stage_count=len(self.config.stages),
            target_rpm=self.current_stage.target_rpm,
            actual_rpm=self.latest_actual_rpm,
            min_warmup_s=self.current_stage.min_warmup_s,
            warmup_elapsed_s=elapsed,
            warmup_remaining_s=remaining,
            temperature_deg_c=trend.temperature_deg_c,
            slope_deg_c_per_min=trend.slope_deg_c_per_min,
            progress_fraction=progress,
            thermal_balance_qualified=self.thermal_balance_qualified,
            ramp_step_index=ramp_step_index,
            ramp_step_count=ramp_step_count,
            ramp_target_rpm=ramp_target,
            ramp_remaining_s=ramp_remaining,
            ramp_speed_reached=ramp_speed_reached,
            speed_command_attempt=self.speed_command_attempts,
            speed_command_max_attempts=1 + self.config.speed_command_max_retries,
            speed_reach_remaining_s=speed_reach_remaining,
            speed_target_reached=self.speed_target_reached,
        )

    def stages_json(self) -> list[dict[str, Any]]:
        return [dict(record) for record in self._stage_records]

    def initial_ramp_json(self) -> list[dict[str, Any]]:
        return [dict(record) for record in self._initial_ramp_records]

    def final_ramp_json(self) -> list[dict[str, Any]]:
        return [dict(record) for record in self._final_ramp_records]

    def _start_current_stage(self, now_monotonic: float) -> None:
        self.status = "waiting_for_speed"
        self.stage_commanded_at_monotonic = now_monotonic
        self.speed_in_tolerance_since = None
        self.warmup_started_at_monotonic = None
        self.latest_actual_rpm = None
        self.latest_speed_valid = False
        self.last_valid_actual_rpm = None
        self.last_valid_speed_at_monotonic = None
        self.speed_feedback_stale_latched = False
        self._reset_speed_command_tracking()
        self.thermal_balance_qualified = False
        self.capture_started_at_monotonic = None
        self.capture_context = None
        self.trend.reset()
        self.current_stage_record.update(
            {
                "status": "waiting_for_speed",
            }
        )

    def _mark_speed_command_sent(
        self,
        record: dict[str, Any],
        now_monotonic: float,
        *,
        status: str,
    ) -> None:
        self.speed_command_attempts += 1
        self.speed_command_sent_at_monotonic = now_monotonic
        self.speed_target_reached = False
        record["status"] = status
        record["command_attempts"] = self.speed_command_attempts
        if self.speed_command_attempts == 1:
            record["command_time_s"] = self._run_time_s(now_monotonic)
        else:
            record.setdefault("retry_times_s", []).append(
                self._run_time_s(now_monotonic)
            )

    def _inherit_current_stage_speed_command(self, now_monotonic: float) -> None:
        self.speed_command_attempts = 1
        self.speed_command_sent_at_monotonic = now_monotonic
        self.speed_target_reached = True
        self.current_stage_record.update(
            {
                "status": "waiting_for_speed",
                "command_attempts": 1,
                "command_time_s": self._run_time_s(now_monotonic),
                "command_inherited_from_initial_ramp": True,
            }
        )

    def _reset_speed_command_tracking(self) -> None:
        self.speed_command_sent_at_monotonic = None
        self.speed_command_attempts = 0
        self.speed_target_reached = False

    def _speed_reach_timeout_event(
        self,
        now_monotonic: float,
    ) -> MultiSpeedWorkflowEvent | None:
        if (
            self.speed_target_reached
            or self.speed_command_sent_at_monotonic is None
            or now_monotonic - self.speed_command_sent_at_monotonic
            < self.config.speed_reach_timeout_s
        ):
            return None

        target_rpm = self._current_speed_command_target_rpm()
        record = self._current_speed_command_record()
        record["last_speed_timeout_time_s"] = self._run_time_s(now_monotonic)
        if self.speed_command_attempts <= self.config.speed_command_max_retries:
            self.speed_command_sent_at_monotonic = None
            record["status"] = "retry_pending"
            if self.status == "initial_ramp":
                kind = "retry_initial_ramp_speed"
            elif self.status == "final_ramp":
                kind = "retry_final_ramp_speed"
            else:
                kind = "retry_stage_speed"
            return MultiSpeedWorkflowEvent(kind, self.current_stage, target_rpm)

        actual = "unavailable" if self.latest_actual_rpm is None else f"{self.latest_actual_rpm:.1f}"
        self.speed_failure_reason = (
            f"Target {target_rpm} rpm was not reached after "
            f"{self.speed_command_attempts} command attempts; actual {actual} rpm."
        )
        record["failure_reason"] = self.speed_failure_reason
        self.fail()
        return MultiSpeedWorkflowEvent("speed_reach_failed", target_rpm=target_rpm)

    def _current_speed_command_target_rpm(self) -> int:
        if self.status == "initial_ramp":
            return self.current_initial_ramp_target_rpm
        if self.status == "final_ramp":
            return self.current_final_ramp_target_rpm
        return self.current_stage.target_rpm

    def _current_speed_command_record(self) -> dict[str, Any]:
        if self.status == "initial_ramp":
            return self._initial_ramp_records[self.initial_ramp_index]
        if self.status == "final_ramp":
            return self._final_ramp_records[self.final_ramp_index]
        return self.current_stage_record

    def _reset_initial_ramp_hold(self) -> None:
        if self.initial_ramp_hold_started_at_monotonic is None:
            return
        self.initial_ramp_hold_started_at_monotonic = None
        record = self._initial_ramp_records[self.initial_ramp_index]
        record["status"] = "commanded"
        record.pop("speed_reached_time_s", None)

    def _reset_final_ramp_hold(self) -> None:
        if self.final_ramp_hold_started_at_monotonic is None:
            return
        self.final_ramp_hold_started_at_monotonic = None
        record = self._final_ramp_records[self.final_ramp_index]
        record["status"] = "commanded"
        record.pop("speed_reached_time_s", None)

    def _last_valid_speed_is_in_tolerance(self) -> bool:
        return (
            self.last_valid_actual_rpm is not None
            and abs(self.last_valid_actual_rpm - self.current_stage.target_rpm)
            <= self.config.speed_tolerance_rpm
        )

    def _speed_feedback_is_fresh(self, now_monotonic: float) -> bool:
        return (
            self.last_valid_speed_at_monotonic is not None
            and now_monotonic - self.last_valid_speed_at_monotonic
            <= self.config.speed_feedback_stale_s
        )

    def _speed_is_stable_at_target(self, now_monotonic: float) -> bool:
        return (
            self._speed_feedback_is_fresh(now_monotonic)
            and self._last_valid_speed_is_in_tolerance()
            and self.speed_in_tolerance_since is not None
            and now_monotonic - self.speed_in_tolerance_since >= self.config.speed_stable_s
        )

    def _warmup_elapsed_s(self, now_monotonic: float) -> float:
        if self.warmup_started_at_monotonic is None:
            return 0.0
        return max(0.0, now_monotonic - self.warmup_started_at_monotonic)

    def _run_time_s(self, now_monotonic: float) -> float:
        return max(0.0, now_monotonic - self.started_at_monotonic)


def build_initial_ramp_speeds(config: MultiSpeedWorkflowConfig) -> list[int]:
    target_rpm = config.stages[0].target_rpm
    ramp = config.initial_ramp
    if target_rpm <= ramp.start_rpm:
        return [target_rpm]

    speeds = []
    speed = ramp.start_rpm
    while speed < target_rpm:
        speeds.append(speed)
        speed += ramp.step_rpm
    if not speeds or speeds[-1] != target_rpm:
        speeds.append(target_rpm)
    return speeds


def build_final_ramp_speeds(config: MultiSpeedWorkflowConfig) -> list[int]:
    start_rpm = config.stages[-1].target_rpm
    if start_rpm <= FINAL_RAMP_STEP_RPM:
        return []

    speeds = []
    speed = start_rpm - FINAL_RAMP_STEP_RPM
    while speed > FINAL_RAMP_STEP_RPM:
        speeds.append(speed)
        speed -= FINAL_RAMP_STEP_RPM
    speeds.append(FINAL_RAMP_STEP_RPM)
    return speeds


def validate_multi_speed_workflow_config(
    config: MultiSpeedWorkflowConfig,
    *,
    min_allowed_rpm: int = 1,
    max_allowed_rpm: int,
    require_temperature_channel: bool = False,
) -> None:
    if not config.stages:
        raise ValueError("Add at least one target speed stage.")
    target_stage_numbers: dict[int, int] = {}
    for index, stage in enumerate(config.stages, start=1):
        if not min_allowed_rpm <= stage.target_rpm <= max_allowed_rpm:
            raise ValueError(
                f"Stage {index} target rpm must be in "
                f"{min_allowed_rpm}..{max_allowed_rpm}."
            )
        if stage.min_warmup_s < MIN_STAGE_WARMUP_S:
            raise ValueError(f"Stage {index} minimum warm-up must be at least 2 minutes.")
        previous_stage = target_stage_numbers.get(stage.target_rpm)
        if previous_stage is not None:
            raise ValueError(
                f"Stage {index} target rpm duplicates stage {previous_stage}: "
                f"{stage.target_rpm} rpm."
            )
        target_stage_numbers[stage.target_rpm] = index
    if require_temperature_channel and not config.temperature_channel.strip():
        raise ValueError("Select an NTC channel for thermal-balance evaluation.")
    if config.thermal_window_s <= 0:
        raise ValueError("Thermal-balance window must be positive.")
    if config.max_abs_slope_deg_c_per_min <= 0:
        raise ValueError("Thermal-balance temperature rate limit must be positive.")
    if config.capture_duration_s <= 0:
        raise ValueError("Stage capture duration must be positive.")
    if config.speed_tolerance_rpm <= 0:
        raise ValueError("Speed tolerance must be positive.")
    if config.speed_stable_s < 0:
        raise ValueError("Speed stable duration must be non-negative.")
    if config.speed_feedback_stale_s <= 0:
        raise ValueError("Speed feedback stale timeout must be positive.")
    if config.speed_reach_timeout_s <= 0:
        raise ValueError("Speed reach timeout must be positive.")
    if config.speed_command_max_retries < 0:
        raise ValueError("Speed command max retries must be non-negative.")
    if config.temperature_stale_s <= 0:
        raise ValueError("Temperature stale timeout must be positive.")
    if not min_allowed_rpm <= config.initial_ramp.start_rpm <= max_allowed_rpm:
        raise ValueError(
            "Initial ramp start rpm must be within spindle safety limits."
        )
    if config.initial_ramp.step_rpm <= 0:
        raise ValueError("Initial ramp step rpm must be positive.")
    if config.initial_ramp.hold_s <= 0:
        raise ValueError("Initial ramp hold duration must be positive.")
