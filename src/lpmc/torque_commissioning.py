from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from typing import Callable

from .controller import ZMotionController
from .conversion import (
    motor_rpm_from_command_speed,
    sv630n_profile_velocity_raw_from_command_speed,
    torque_nm_to_per_mille,
    torque_per_mille_to_nm,
    torque_per_mille_to_percent,
    torque_percent_to_per_mille,
)
from .errors import ConfigurationError, SafetyError
from .models import AxisState, DriveNodeState, TorqueAxisConfiguration


MAX_TARGET_PER_MILLE = 1000
MAX_ACTUAL_TORQUE_PER_MILLE = 1000
MAX_HOLD_SECONDS = 30.0
MAX_PROFILE_SECONDS = 30.0
MAX_DISPLACEMENT_COUNTS = 100000.0
MAX_FEEDBACK_SPEED_COUNTS_S = 40000.0
# The formal UI converts the same 50 mm / 20 mm/s physical guards with each
# axis scale. Z therefore needs 200000 counts and 80000 counts/s while X/Y keep
# the old limits. Direct raw-count callers retain the conservative defaults.
MAX_ABSOLUTE_DISPLACEMENT_COUNTS = 200000.0
MAX_ABSOLUTE_FEEDBACK_SPEED_COUNTS_S = 80000.0
MAX_INTERNAL_SPEED_LIMIT_RPM = 6000
MIN_POLL_INTERVAL_SECONDS = 0.02
EXPECTED_CST_MODE_DISPLAY = 10
COMMAND_PROBE_PER_MILLE = 10
COMMAND_CONFIRMATION_SECONDS = 0.1
COMMAND_READBACK_TOLERANCE_PER_MILLE = 2.0


@dataclass(frozen=True, slots=True)
class TorqueTestRequest:
    axis: int
    target_per_mille: int
    max_actual_per_mille: int
    command_counts_per_motor_revolution: float
    hold_seconds: float = 8.0
    ramp_per_mille_per_second: float = 50.0
    torque_fall_per_mille_per_second: float = 1000.0
    max_displacement_counts: float = 10000.0
    max_feedback_speed_counts_s: float = 40000.0
    rated_torque_nm: float = 1.27
    poll_interval_seconds: float = MIN_POLL_INTERVAL_SECONDS
    allow_vertical_axis: bool = False
    displacement_hard_limit_counts: float = MAX_DISPLACEMENT_COUNTS
    feedback_speed_hard_limit_counts_s: float = MAX_FEEDBACK_SPEED_COUNTS_S

    def __post_init__(self) -> None:
        if self.axis not in (0, 1, 2):
            raise ConfigurationError("Torque commissioning axis must be 0, 1, or 2")
        if self.axis == 2 and not self.allow_vertical_axis:
            raise SafetyError("Axis 2 is vertical; explicit allow_vertical_axis=True is required")
        if not 0 < abs(int(self.target_per_mille)) <= MAX_TARGET_PER_MILLE:
            raise ConfigurationError(
                f"Torque target magnitude must be in [1, {MAX_TARGET_PER_MILLE}] per mille"
            )
        if not abs(int(self.target_per_mille)) <= int(self.max_actual_per_mille):
            raise SafetyError("Torque target exceeds the actual-torque guard")
        if not 1 <= int(self.max_actual_per_mille) <= MAX_ACTUAL_TORQUE_PER_MILLE:
            raise ConfigurationError(
                f"Actual-torque guard must be in [1, {MAX_ACTUAL_TORQUE_PER_MILLE}] per mille"
            )
        _finite_range(
            "command_counts_per_motor_revolution",
            self.command_counts_per_motor_revolution,
            1.0,
            1_000_000_000.0,
        )
        _finite_range("hold_seconds", self.hold_seconds, 0.1, MAX_HOLD_SECONDS)
        _finite_range("ramp_per_mille_per_second", self.ramp_per_mille_per_second, 1.0, 1000.0)
        _finite_range(
            "torque_fall_per_mille_per_second",
            self.torque_fall_per_mille_per_second,
            self.ramp_per_mille_per_second,
            1000.0,
        )
        if self.smooth_ramp_seconds > MAX_PROFILE_SECONDS:
            raise ConfigurationError(
                f"Smooth torque ramp would take {self.smooth_ramp_seconds:g} s; "
                f"increase ramp_per_mille_per_second to keep it within {MAX_PROFILE_SECONDS:g} s"
            )
        if self.smooth_unload_seconds > MAX_PROFILE_SECONDS:
            raise ConfigurationError(
                f"Smooth torque unload would take {self.smooth_unload_seconds:g} s; "
                "increase torque_fall_per_mille_per_second to keep it within "
                f"{MAX_PROFILE_SECONDS:g} s"
            )
        _finite_range(
            "displacement_hard_limit_counts",
            self.displacement_hard_limit_counts,
            1.0,
            MAX_ABSOLUTE_DISPLACEMENT_COUNTS,
        )
        _finite_range(
            "feedback_speed_hard_limit_counts_s",
            self.feedback_speed_hard_limit_counts_s,
            1.0,
            MAX_ABSOLUTE_FEEDBACK_SPEED_COUNTS_S,
        )
        _finite_range(
            "max_displacement_counts",
            self.max_displacement_counts,
            1.0,
            self.displacement_hard_limit_counts,
        )
        _finite_range(
            "max_feedback_speed_counts_s",
            self.max_feedback_speed_counts_s,
            1.0,
            self.feedback_speed_hard_limit_counts_s,
        )
        if self.motor_speed_limit_rpm > MAX_INTERNAL_SPEED_LIMIT_RPM:
            raise ConfigurationError(
                f"Motor speed limit {self.motor_speed_limit_rpm:g} rpm exceeds the SV630N "
                f"limit {MAX_INTERNAL_SPEED_LIMIT_RPM} rpm"
            )
        if self.max_profile_velocity_raw > 0x7FFFFFFF:
            raise ConfigurationError("Calculated 0x607F raw velocity limit exceeds 2147483647")
        _finite_range("rated_torque_nm", self.rated_torque_nm, 0.001, 10000.0)
        _finite_range(
            "poll_interval_seconds", self.poll_interval_seconds, MIN_POLL_INTERVAL_SECONDS, 0.2
        )

    @property
    def target_percent(self) -> float:
        return torque_per_mille_to_percent(self.target_per_mille)

    @property
    def target_newton_metre(self) -> float:
        return torque_per_mille_to_nm(self.target_per_mille, self.rated_torque_nm)

    @property
    def probe_command_per_mille(self) -> int:
        magnitude = min(abs(self.target_per_mille), COMMAND_PROBE_PER_MILLE)
        return magnitude if self.target_per_mille > 0 else -magnitude

    @property
    def smooth_ramp_seconds(self) -> float:
        delta = abs(self.target_per_mille - self.probe_command_per_mille)
        return 1.5 * delta / self.ramp_per_mille_per_second

    @property
    def smooth_unload_seconds(self) -> float:
        return 1.5 * abs(self.target_per_mille) / self.torque_fall_per_mille_per_second

    @property
    def motor_speed_limit_rpm(self) -> float:
        return motor_rpm_from_command_speed(
            self.max_feedback_speed_counts_s,
            self.command_counts_per_motor_revolution,
        )

    @property
    def internal_speed_limit_rpm(self) -> int:
        # 0x2007:14/:15 accept whole rpm. Rounding down keeps the drive-side
        # guard no less conservative than the PC feedback-speed threshold.
        return max(1, math.floor(self.motor_speed_limit_rpm + 1e-12))

    @property
    def max_profile_velocity_raw(self) -> int:
        return sv630n_profile_velocity_raw_from_command_speed(
            self.max_feedback_speed_counts_s,
            self.command_counts_per_motor_revolution,
        )

    @classmethod
    def from_percent(cls, *, percent: float, **kwargs: object) -> "TorqueTestRequest":
        return cls(target_per_mille=torque_percent_to_per_mille(percent), **kwargs)

    @classmethod
    def from_newton_metre(
        cls,
        *,
        torque_nm: float,
        rated_torque_nm: float,
        **kwargs: object,
    ) -> "TorqueTestRequest":
        return cls(
            target_per_mille=torque_nm_to_per_mille(torque_nm, rated_torque_nm),
            rated_torque_nm=rated_torque_nm,
            **kwargs,
        )


@dataclass(frozen=True, slots=True)
class SmoothTorqueUpdate:
    command_per_mille: int
    progress: float
    complete: bool


class SmoothTorqueProfile:
    """Time-based cubic smoothstep profile with a bounded maximum torque slope."""

    def __init__(
        self,
        *,
        start_per_mille: int,
        end_per_mille: int,
        max_rate_per_mille_per_second: float,
        start_time: float,
    ) -> None:
        self.start_per_mille = int(start_per_mille)
        self.end_per_mille = int(end_per_mille)
        self.max_rate_per_mille_per_second = float(max_rate_per_mille_per_second)
        self.start_time = float(start_time)
        if not math.isfinite(self.max_rate_per_mille_per_second):
            raise ConfigurationError("Smooth torque profile rate must be finite")
        if self.max_rate_per_mille_per_second <= 0:
            raise ConfigurationError("Smooth torque profile rate must be positive")

    @property
    def duration_seconds(self) -> float:
        delta = abs(self.end_per_mille - self.start_per_mille)
        return 1.5 * delta / self.max_rate_per_mille_per_second

    def update(self, now: float) -> SmoothTorqueUpdate:
        duration = self.duration_seconds
        elapsed = max(0.0, float(now) - self.start_time)
        progress = 1.0 if duration <= 0.0 else min(1.0, elapsed / duration)
        smooth = progress * progress * (3.0 - 2.0 * progress)
        command = round(
            self.start_per_mille
            + (self.end_per_mille - self.start_per_mille) * smooth
        )
        return SmoothTorqueUpdate(
            command_per_mille=command,
            progress=progress,
            complete=progress >= 1.0,
        )


@dataclass(frozen=True, slots=True)
class TorqueTestSample:
    phase: str
    elapsed_seconds: float
    commanded_per_mille: int
    axis_state: AxisState
    drive_state: DriveNodeState
    max_abs_actual_per_mille: int
    controller_dac_per_mille: float | None = None
    drive_target_per_mille: int | None = None
    fast_actual_per_mille: int | None = None
    target_reached: bool = False
    hold_elapsed_seconds: float = 0.0
    hold_remaining_seconds: float | None = None
    message: str = ""


@dataclass(frozen=True, slots=True)
class TorqueTestResult:
    request: TorqueTestRequest
    completed: bool
    stopped_by_user: bool
    failure: str | None
    cleanup_errors: tuple[str, ...]
    original_configuration: TorqueAxisConfiguration | None
    before_axis: AxisState | None
    after_axis: AxisState | None
    after_drive: DriveNodeState | None
    final_master_enabled: bool | None
    max_abs_actual_per_mille: int
    max_abs_fast_actual_per_mille: int
    last_commanded_per_mille: int
    last_controller_dac_per_mille: float | None
    last_drive_target_per_mille: int | None
    command_path_verified: bool
    probe_command_path_verified: bool
    target_command_path_verified: bool
    target_controller_dac_per_mille: float | None
    target_drive_target_per_mille: int | None
    target_reached: bool
    hold_completed: bool
    hold_elapsed_seconds: float
    normal_unload_completed: bool
    elapsed_seconds: float

    @property
    def succeeded(self) -> bool:
        return (
            self.completed
            and not self.stopped_by_user
            and self.failure is None
            and not self.cleanup_errors
            and self.final_master_enabled is False
            and self.after_axis is not None
            and not self.after_axis.enabled
            and self.original_configuration is not None
            and self.command_path_verified
            and self.target_reached
            and self.hold_completed
            and self.normal_unload_completed
            and self.after_axis.axis_type == self.original_configuration.axis_type
            and self.after_axis.drive_profile == self.original_configuration.drive_profile
        )


TorqueSampleCallback = Callable[[TorqueTestSample], None]
TorqueFinishedCallback = Callable[[TorqueTestResult], None]


class _UserStop(RuntimeError):
    pass


class TorqueTestTask:
    def __init__(
        self,
        controller: ZMotionController,
        request: TorqueTestRequest,
        *,
        on_sample: TorqueSampleCallback | None = None,
        on_finished: TorqueFinishedCallback | None = None,
    ) -> None:
        self.controller = controller
        self.request = request
        self.on_sample = on_sample
        self.on_finished = on_finished
        self.result: TorqueTestResult | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            raise SafetyError("A guarded torque task is already running")
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name=f"lpmc-guarded-torque-axis-{self.request.axis}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def join(self, timeout: float | None = None) -> None:
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def _run(self) -> None:
        self.result = execute_guarded_torque(
            self.controller,
            self.request,
            stop_event=self._stop_event,
            on_sample=self.on_sample,
        )
        if self.on_finished is not None:
            try:
                self.on_finished(self.result)
            except Exception:
                pass


def execute_guarded_torque(
    controller: ZMotionController,
    request: TorqueTestRequest,
    *,
    stop_event: threading.Event | None = None,
    on_sample: TorqueSampleCallback | None = None,
) -> TorqueTestResult:
    """Run a single-axis constant-torque CST task with guarded cleanup.

    This PC-side guard is not safety-rated. Emergency stop, hard limits, brakes,
    gravity protection and mechanical stops remain mandatory.
    """

    started = time.monotonic()
    stop = stop_event or threading.Event()
    completed = False
    stopped_by_user = False
    failure: str | None = None
    cleanup_errors: list[str] = []
    original: TorqueAxisConfiguration | None = None
    before_axis: AxisState | None = None
    after_axis: AxisState | None = None
    after_drive: DriveNodeState | None = None
    final_master: bool | None = None
    max_actual = 0
    max_fast_actual = 0
    last_command = 0
    last_controller_dac: float | None = None
    last_drive_target: int | None = None
    command_path_verified = False
    probe_command_path_verified = False
    target_command_path_verified = False
    target_controller_dac: float | None = None
    target_drive_target: int | None = None
    target_reached = False
    hold_completed = False
    hold_elapsed = 0.0
    normal_unload_completed = False
    writes_started = False

    try:
        before_axis, original = _preflight(controller, request)
        _emit(on_sample, "preflight", started, 0, before_axis, controller.read_drive_node(request.axis), 0)
        _raise_if_stopped(stop)

        writes_started = True
        controller.configure_torque_axis(
            request.axis,
            drive_profile=30,
            max_torque_per_mille=request.max_actual_per_mille,
            max_profile_velocity_raw=request.max_profile_velocity_raw,
            internal_speed_limit_rpm=request.internal_speed_limit_rpm,
            positive_torque_limit_per_mille=request.max_actual_per_mille,
            negative_torque_limit_per_mille=request.max_actual_per_mille,
        )
        controller.set_master_enabled(True)
        controller.set_axis_enabled(request.axis, True)

        enable_deadline = time.monotonic() + 2.0
        while True:
            _raise_if_stopped(stop)
            state, drive, actual, fast_actual, controller_dac, drive_target = _checked_sample(
                controller,
                request,
                before_axis.feedback_position,
                require_cst_mode=False,
                expected_command=0,
            )
            max_actual = max(max_actual, actual)
            max_fast_actual = max(max_fast_actual, fast_actual)
            last_controller_dac = controller_dac
            last_drive_target = drive_target
            _emit(
                on_sample,
                "enabling",
                started,
                0,
                state,
                drive,
                max_actual,
                controller_dac,
                drive_target,
                fast_actual,
            )
            if (
                state.enabled
                and drive.mode_display == EXPECTED_CST_MODE_DISPLAY
                and bool((drive.status_word or 0) & 0x04)
            ):
                break
            if time.monotonic() >= enable_deadline:
                raise SafetyError(
                    f"Axis {request.axis} did not reach operation enabled; "
                    f"statusword=0x{(drive.status_word or 0):04X}"
                )
            stop.wait(request.poll_interval_seconds)

        probe_command = request.probe_command_per_mille
        controller.set_torque_per_mille(
            request.axis,
            probe_command,
            max_abs_per_mille=request.max_actual_per_mille,
        )
        last_command = probe_command
        confirmation_deadline = time.monotonic() + COMMAND_CONFIRMATION_SECONDS
        while True:
            _raise_if_stopped(stop)
            state, drive, actual, fast_actual, controller_dac, drive_target = _checked_sample(
                controller,
                request,
                before_axis.feedback_position,
                expected_command=probe_command,
            )
            max_actual = max(max_actual, actual)
            max_fast_actual = max(max_fast_actual, fast_actual)
            last_controller_dac = controller_dac
            last_drive_target = drive_target
            _emit(
                on_sample,
                "verifying",
                started,
                probe_command,
                state,
                drive,
                max_actual,
                controller_dac,
                drive_target,
                fast_actual,
                "Checking ECI3428 DAC against SV630N target torque 0x6071",
            )
            if time.monotonic() >= confirmation_deadline:
                _require_command_path(probe_command, controller_dac, drive_target)
                probe_command_path_verified = True
                break
            stop.wait(request.poll_interval_seconds)

        ramp = SmoothTorqueProfile(
            start_per_mille=probe_command,
            end_per_mille=request.target_per_mille,
            max_rate_per_mille_per_second=request.ramp_per_mille_per_second,
            start_time=time.monotonic(),
        )
        while True:
            _raise_if_stopped(stop)
            now = time.monotonic()
            state, drive, actual, fast_actual, controller_dac, drive_target = _checked_sample(
                controller,
                request,
                before_axis.feedback_position,
                expected_command=last_command,
            )
            max_actual = max(max_actual, actual)
            max_fast_actual = max(max_fast_actual, fast_actual)
            last_controller_dac = controller_dac
            last_drive_target = drive_target
            profile = ramp.update(now)
            _emit(
                on_sample,
                "ramping",
                started,
                last_command,
                state,
                drive,
                max_actual,
                controller_dac,
                drive_target,
                fast_actual,
                message=(
                    f"平滑升矩 {profile.progress * 100:.1f}%，"
                    f"目标 {request.target_per_mille:+d}‰"
                ),
            )
            if profile.complete and last_command == request.target_per_mille:
                break
            next_command = profile.command_per_mille
            if next_command != last_command:
                _raise_if_stopped(stop)
                controller.set_torque_per_mille(
                    request.axis,
                    next_command,
                    max_abs_per_mille=request.max_actual_per_mille,
                )
                last_command = next_command
                _raise_if_stopped(stop)
            stop.wait(request.poll_interval_seconds)

        target_confirmation_started = time.monotonic()
        while True:
            _raise_if_stopped(stop)
            now = time.monotonic()
            state, drive, actual, fast_actual, controller_dac, drive_target = _checked_sample(
                controller,
                request,
                before_axis.feedback_position,
                expected_command=request.target_per_mille,
            )
            max_actual = max(max_actual, actual)
            max_fast_actual = max(max_fast_actual, fast_actual)
            last_controller_dac = controller_dac
            last_drive_target = drive_target
            confirmation_elapsed = now - target_confirmation_started
            _emit(
                on_sample,
                "target-confirming",
                started,
                request.target_per_mille,
                state,
                drive,
                max_actual,
                controller_dac,
                drive_target,
                fast_actual,
                message=(
                    "目标力矩已下发，正在连续确认 "
                    f"DAC/0x6071（{confirmation_elapsed:.2f}/"
                    f"{COMMAND_CONFIRMATION_SECONDS:.2f} s）"
                ),
            )
            if confirmation_elapsed >= COMMAND_CONFIRMATION_SECONDS:
                _require_command_path(
                    request.target_per_mille,
                    controller_dac,
                    drive_target,
                )
                target_command_path_verified = True
                command_path_verified = (
                    probe_command_path_verified and target_command_path_verified
                )
                target_controller_dac = controller_dac
                target_drive_target = drive_target
                target_reached = True
                break
            stop.wait(request.poll_interval_seconds)

        hold_started = time.monotonic()
        hold_deadline = hold_started + request.hold_seconds
        while True:
            _raise_if_stopped(stop)
            now = time.monotonic()
            state, drive, actual, fast_actual, controller_dac, drive_target = _checked_sample(
                controller,
                request,
                before_axis.feedback_position,
                expected_command=request.target_per_mille,
            )
            max_actual = max(max_actual, actual)
            max_fast_actual = max(max_fast_actual, fast_actual)
            last_controller_dac = controller_dac
            last_drive_target = drive_target
            hold_elapsed = min(request.hold_seconds, max(0.0, now - hold_started))
            hold_remaining = max(0.0, hold_deadline - now)
            _emit(
                on_sample,
                "holding",
                started,
                request.target_per_mille,
                state,
                drive,
                max_actual,
                controller_dac,
                drive_target,
                fast_actual,
                message=(
                    f"恒力矩保持 {hold_elapsed:.2f}/{request.hold_seconds:.2f} s"
                ),
                target_reached=True,
                hold_elapsed_seconds=hold_elapsed,
                hold_remaining_seconds=hold_remaining,
            )
            if now >= hold_deadline:
                hold_elapsed = request.hold_seconds
                hold_completed = True
                break
            stop.wait(
                min(
                    request.poll_interval_seconds,
                    max(0.0, hold_deadline - time.monotonic()),
                )
            )

        unload = SmoothTorqueProfile(
            start_per_mille=request.target_per_mille,
            end_per_mille=0,
            max_rate_per_mille_per_second=request.torque_fall_per_mille_per_second,
            start_time=time.monotonic(),
        )
        while True:
            _raise_if_stopped(stop)
            now = time.monotonic()
            state, drive, actual, fast_actual, controller_dac, drive_target = _checked_sample(
                controller,
                request,
                before_axis.feedback_position,
                expected_command=last_command,
            )
            max_actual = max(max_actual, actual)
            max_fast_actual = max(max_fast_actual, fast_actual)
            last_controller_dac = controller_dac
            last_drive_target = drive_target
            profile = unload.update(now)
            _emit(
                on_sample,
                "unloading",
                started,
                last_command,
                state,
                drive,
                max_actual,
                controller_dac,
                drive_target,
                fast_actual,
                message=f"正常平滑卸矩 {profile.progress * 100:.1f}%",
                target_reached=True,
                hold_elapsed_seconds=hold_elapsed,
                hold_remaining_seconds=0.0,
            )
            if profile.complete and last_command == 0:
                _require_command_path(0, controller_dac, drive_target)
                normal_unload_completed = True
                completed = True
                break
            next_command = profile.command_per_mille
            if next_command != last_command:
                _raise_if_stopped(stop)
                controller.set_torque_per_mille(
                    request.axis,
                    next_command,
                    max_abs_per_mille=request.max_actual_per_mille,
                )
                last_command = next_command
                _raise_if_stopped(stop)
            stop.wait(request.poll_interval_seconds)
    except _UserStop as exc:
        stopped_by_user = True
        failure = str(exc)
    except BaseException as exc:
        failure = f"{type(exc).__name__}: {exc}"
    finally:
        if writes_started:
            cleanup_errors.extend(_cleanup(controller, request.axis, original))
            try:
                after_axis = controller.read_axis(request.axis, request.rated_torque_nm)
            except BaseException as exc:
                cleanup_errors.append(f"read final axis: {type(exc).__name__}: {exc}")
            try:
                after_drive = controller.read_drive_node(request.axis)
            except BaseException as exc:
                cleanup_errors.append(f"read final drive: {type(exc).__name__}: {exc}")
            try:
                final_master = controller.master_enabled()
            except BaseException as exc:
                cleanup_errors.append(f"read final WDOG: {type(exc).__name__}: {exc}")
            if after_axis is not None and after_axis.enabled:
                cleanup_errors.append(f"unsafe final state: axis {request.axis} remains enabled")
            if final_master:
                cleanup_errors.append("unsafe final state: WDOG remains enabled")

    return TorqueTestResult(
        request=request,
        completed=completed,
        stopped_by_user=stopped_by_user,
        failure=failure,
        cleanup_errors=tuple(cleanup_errors),
        original_configuration=original,
        before_axis=before_axis,
        after_axis=after_axis,
        after_drive=after_drive,
        final_master_enabled=final_master,
        max_abs_actual_per_mille=max_actual,
        max_abs_fast_actual_per_mille=max_fast_actual,
        last_commanded_per_mille=last_command,
        last_controller_dac_per_mille=last_controller_dac,
        last_drive_target_per_mille=last_drive_target,
        command_path_verified=command_path_verified,
        probe_command_path_verified=probe_command_path_verified,
        target_command_path_verified=target_command_path_verified,
        target_controller_dac_per_mille=target_controller_dac,
        target_drive_target_per_mille=target_drive_target,
        target_reached=target_reached,
        hold_completed=hold_completed,
        hold_elapsed_seconds=hold_elapsed,
        normal_unload_completed=normal_unload_completed,
        elapsed_seconds=time.monotonic() - started,
    )


def _preflight(
    controller: ZMotionController,
    request: TorqueTestRequest,
) -> tuple[AxisState, TorqueAxisConfiguration]:
    bus = controller.read_bus_state(slot=0, expected_nodes=3)
    if bus.node_count != 3:
        raise SafetyError(f"Expected 3 EtherCAT nodes, got {bus.node_count}")
    if any(
        not node.exists or node.communication_error or node.node_error or node.read_error
        for node in bus.nodes[:3]
    ):
        raise SafetyError("All three EtherCAT nodes must be operational before torque mode")

    axes = controller.read_axes((0, 1, 2))
    enabled = [state.axis for state in axes if state.enabled]
    if enabled:
        raise SafetyError(f"All axes must start disabled; enabled axes: {enabled}")
    if controller.master_enabled():
        raise SafetyError("WDOG must start at 0 for torque commissioning")
    for state in axes:
        if state.axis_type != 65 or state.axis_address != state.axis + 1 or state.drive_profile != 30:
            raise SafetyError(
                f"Axis {state.axis} mapping mismatch: ATYPE={state.axis_type}, "
                f"AXIS_ADDRESS={state.axis_address}, DRIVE_PROFILE={state.drive_profile}"
            )
        if state.status_word != 0 or not state.idle:
            raise SafetyError(
                f"Axis {state.axis} must start idle without controller errors; "
                f"idle={state.idle}, AXISSTATUS=0x{state.status_word:X}"
            )
        drive = controller.read_drive_node(state.axis)
        _require_drive_healthy(state.axis, drive)
        if drive.mode_display != 8:
            raise SafetyError(f"Drive node {state.axis} must start in CSP mode 8")
    target = axes[request.axis]
    if not math.isfinite(target.feedback_position):
        raise SafetyError("Initial feedback position is not finite")
    return target, controller.read_torque_axis_configuration(request.axis)


def _checked_sample(
    controller: ZMotionController,
    request: TorqueTestRequest,
    start_position: float,
    *,
    require_cst_mode: bool = True,
    expected_command: int | None = None,
) -> tuple[AxisState, DriveNodeState, int, int, float, int]:
    state = controller.read_axis(request.axis, request.rated_torque_nm)
    drive = controller.read_drive_node(request.axis)
    controller_dac, drive_target = controller.read_torque_command_path(request.axis)
    if state.status_word != 0:
        raise SafetyError(f"Axis {request.axis} AXISSTATUS became 0x{state.status_word:X}")
    _require_drive_healthy(request.axis, drive)
    if require_cst_mode and drive.mode_display != EXPECTED_CST_MODE_DISPLAY:
        raise SafetyError(
            f"Drive node {request.axis} is not in CST mode {EXPECTED_CST_MODE_DISPLAY}: "
            f"{drive.mode_display}"
        )
    actual = drive.actual_torque_per_mille
    if actual is None:
        raise SafetyError("Actual torque feedback is unavailable")
    absolute_actual = abs(actual)
    if absolute_actual > request.max_actual_per_mille:
        raise SafetyError(
            f"Actual torque {actual} per mille exceeds guard {request.max_actual_per_mille}"
        )
    displacement = abs(state.feedback_position - start_position)
    if displacement > request.max_displacement_counts:
        raise SafetyError(
            f"Feedback displacement {displacement:g} counts exceeds guard "
            f"{request.max_displacement_counts:g}"
        )
    speed = abs(state.feedback_speed)
    if not math.isfinite(speed) or speed > request.max_feedback_speed_counts_s:
        raise SafetyError(
            f"Feedback speed {speed:g} counts/s exceeds guard "
            f"{request.max_feedback_speed_counts_s:g}"
        )
    fast_actual = 0 if state.torque is None else abs(state.torque.per_mille)
    if expected_command is not None:
        _require_command_path(expected_command, controller_dac, drive_target)
    return state, drive, absolute_actual, fast_actual, controller_dac, drive_target


def _require_command_path(
    expected_command: int,
    controller_dac: float,
    drive_target: int,
) -> None:
    if not math.isclose(
        controller_dac,
        expected_command,
        rel_tol=0.0,
        abs_tol=COMMAND_READBACK_TOLERANCE_PER_MILLE,
    ):
        raise SafetyError(
            f"ECI3428 DAC readback {controller_dac:g} per mille does not follow command "
            f"{expected_command} per mille"
        )
    if abs(drive_target - expected_command) > COMMAND_READBACK_TOLERANCE_PER_MILLE:
        raise SafetyError(
            f"SV630N target torque 0x6071={drive_target} per mille does not follow ECI3428 "
            f"command {expected_command} per mille; CST PDO command path is not verified"
        )


def _require_drive_healthy(axis: int, drive: DriveNodeState) -> None:
    node = drive.bus_node
    if not node.exists or node.communication_error or node.node_error or node.read_error:
        raise SafetyError(f"Drive node {axis} EtherCAT state is not healthy")
    if drive.read_errors:
        raise SafetyError(f"Drive node {axis} SDO read failed: {drive.read_errors}")
    if drive.standard_error_code or drive.manufacturer_fault_code:
        raise SafetyError(
            f"Drive node {axis} has an active error/warning: "
            f"0x603F=0x{(drive.standard_error_code or 0):X}, "
            f"0x203F=0x{(drive.manufacturer_fault_code or 0):X}"
        )


def _cleanup(
    controller: ZMotionController,
    axis: int,
    original: TorqueAxisConfiguration | None,
) -> tuple[str, ...]:
    errors: list[str] = []
    for name, action in (
        ("command torque zero", lambda: controller.set_torque_per_mille(axis, 0, max_abs_per_mille=1000)),
        ("zero torque", lambda: controller.zero_torque(axis, disable=False)),
        ("disable axis", lambda: controller.set_axis_enabled(axis, False)),
        ("WDOG off", lambda: controller.set_master_enabled(False)),
    ):
        try:
            action()
        except BaseException as exc:
            errors.append(f"{name}: {type(exc).__name__}: {exc}")
    if original is not None:
        try:
            controller.restore_torque_axis_configuration(axis, original)
        except BaseException as exc:
            errors.append(f"restore torque configuration: {type(exc).__name__}: {exc}")
    return tuple(errors)


def _raise_if_stopped(stop_event: threading.Event) -> None:
    if stop_event.is_set():
        raise _UserStop("Stopped by user")


def _emit(
    callback: TorqueSampleCallback | None,
    phase: str,
    started: float,
    command: int,
    state: AxisState,
    drive: DriveNodeState,
    maximum: int,
    controller_dac: float | None = None,
    drive_target: int | None = None,
    fast_actual: int | None = None,
    message: str = "",
    target_reached: bool = False,
    hold_elapsed_seconds: float = 0.0,
    hold_remaining_seconds: float | None = None,
) -> None:
    if callback is None:
        return
    try:
        callback(
            TorqueTestSample(
                phase=phase,
                elapsed_seconds=time.monotonic() - started,
                commanded_per_mille=command,
                axis_state=state,
                drive_state=drive,
                max_abs_actual_per_mille=maximum,
                controller_dac_per_mille=controller_dac,
                drive_target_per_mille=drive_target,
                fast_actual_per_mille=fast_actual,
                target_reached=target_reached,
                hold_elapsed_seconds=hold_elapsed_seconds,
                hold_remaining_seconds=hold_remaining_seconds,
                message=message,
            )
        )
    except Exception:
        pass


def _finite_range(name: str, value: float, low: float, high: float) -> None:
    number = float(value)
    if not math.isfinite(number) or not low <= number <= high:
        raise ConfigurationError(f"{name} must be finite and in [{low:g}, {high:g}]")
