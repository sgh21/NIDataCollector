from __future__ import annotations

import math
import threading
import time
from dataclasses import asdict, dataclass
from typing import Callable, Iterable

from .controller import ZMotionController
from .errors import ConfigurationError, SafetyError
from .models import AxisMotionParameters, AxisState, DriveNodeState


MAX_COMMISSIONING_DISTANCE = 100000.0
MAX_COMMISSIONING_SPEED = 10000.0
MAX_COMMISSIONING_ACCELERATION = 100000.0
# Formal physical-unit callers may raise the per-request count ceilings only
# enough to represent the confirmed 4000 counts/mm Z scale at the same physical
# 50 mm / 5 mm/s / 50 mm/s² limits. Raw commissioning callers retain the older
# defaults above.
MAX_ABSOLUTE_DISTANCE_COUNTS = 200000.0
MAX_ABSOLUTE_SPEED_COUNTS_S = 20000.0
MAX_ABSOLUTE_ACCELERATION_COUNTS_S2 = 200000.0
MAX_COMMISSIONING_TORQUE_PER_MILLE = 1000
MAX_COMMISSIONING_HOLD_SECONDS = 30.0
MAX_COMMISSIONING_TIMEOUT_SECONDS = 300.0
POLL_INTERVAL_SECONDS = 0.05

KNOWN_E952_STANDARD_ERROR = 0x5444
KNOWN_E952_MANUFACTURER_ERROR = 0x09520952
KNOWN_E952_ACTIVE_DI_STATUS = 29
MAX_E952_ESCAPE_DISTANCE = 25000.0
MAX_E952_ESCAPE_SPEED = 5000.0
MAX_E952_ESCAPE_ACCELERATION = 10000.0
MAX_E952_ESCAPE_TORQUE_PER_MILLE = 200
MAX_E952_ESCAPE_HOLD_SECONDS = 3.0


@dataclass(frozen=True, slots=True)
class JogRequest:
    axis: int
    distance: float | None = None
    speed: float = 100.0
    acceleration: float = 100.0
    deceleration: float = 100.0
    torque_limit_per_mille: int = 200
    hold_seconds: float = 3.0
    timeout_seconds: float | None = None
    soft_limit_min: float | None = None
    soft_limit_max: float | None = None
    target_position: float | None = None
    allow_e952_positive_escape: bool = False
    max_distance_counts: float = MAX_COMMISSIONING_DISTANCE
    max_speed_counts_s: float = MAX_COMMISSIONING_SPEED
    max_acceleration_counts_s2: float = MAX_COMMISSIONING_ACCELERATION

    def __post_init__(self) -> None:
        if self.axis not in (0, 1, 2):
            raise ConfigurationError("Commissioning axis must be 0, 1, or 2")
        for name, value, maximum in (
            ("max_distance_counts", self.max_distance_counts, MAX_ABSOLUTE_DISTANCE_COUNTS),
            ("max_speed_counts_s", self.max_speed_counts_s, MAX_ABSOLUTE_SPEED_COUNTS_S),
            (
                "max_acceleration_counts_s2",
                self.max_acceleration_counts_s2,
                MAX_ABSOLUTE_ACCELERATION_COUNTS_S2,
            ),
        ):
            if not math.isfinite(value) or not 1.0 <= value <= maximum:
                raise ConfigurationError(f"{name} must be finite and in [1, {maximum:g}]")
        if (self.distance is None) == (self.target_position is None):
            raise ConfigurationError(
                "Provide exactly one of relative distance or absolute target position"
            )
        if self.distance is not None:
            if not math.isfinite(self.distance) or not (
                0 < abs(self.distance) <= self.max_distance_counts
            ):
                raise ConfigurationError(
                    "Commissioning distance magnitude must be in "
                    f"(0, {self.max_distance_counts:g}]"
                )
        elif self.target_position is None or not math.isfinite(self.target_position):
            raise ConfigurationError("Absolute target position must be finite")
        if not math.isfinite(self.speed) or not 0 < self.speed <= self.max_speed_counts_s:
            raise ConfigurationError(
                f"Commissioning speed must be in (0, {self.max_speed_counts_s:g}]"
            )
        for name, value in (
            ("acceleration", self.acceleration),
            ("deceleration", self.deceleration),
        ):
            if not math.isfinite(value) or not 0 < value <= self.max_acceleration_counts_s2:
                raise ConfigurationError(
                    f"Commissioning {name} must be in "
                    f"(0, {self.max_acceleration_counts_s2:g}]"
                )
        if not 1 <= self.torque_limit_per_mille <= MAX_COMMISSIONING_TORQUE_PER_MILLE:
            raise ConfigurationError(
                "Commissioning torque guard must be in "
                f"[1, {MAX_COMMISSIONING_TORQUE_PER_MILLE}] per mille"
            )
        if not math.isfinite(self.hold_seconds) or not (
            0 <= self.hold_seconds <= MAX_COMMISSIONING_HOLD_SECONDS
        ):
            raise ConfigurationError(
                f"Commissioning hold must be in [0, {MAX_COMMISSIONING_HOLD_SECONDS:g}] seconds"
            )
        if self.timeout_seconds is not None:
            timeout = float(self.timeout_seconds)
            if not math.isfinite(timeout) or timeout <= 0:
                raise ConfigurationError("Commissioning timeout must be positive and finite")
            if timeout > MAX_COMMISSIONING_TIMEOUT_SECONDS:
                raise ConfigurationError(
                    "Commissioning timeout must not exceed "
                    f"{MAX_COMMISSIONING_TIMEOUT_SECONDS:g} seconds"
                )
        if self.distance is not None:
            self.timeout_for_distance(self.distance)
        if (self.soft_limit_min is None) != (self.soft_limit_max is None):
            raise ConfigurationError("Both software position limits must be provided together")
        if self.soft_limit_min is not None and self.soft_limit_max is not None:
            if not math.isfinite(self.soft_limit_min) or not math.isfinite(self.soft_limit_max):
                raise ConfigurationError("Software position limits must be finite")
            if self.soft_limit_min >= self.soft_limit_max:
                raise ConfigurationError("Software position minimum must be below maximum")
        if self.target_position is not None:
            if self.soft_limit_min is None or self.soft_limit_max is None:
                raise ConfigurationError(
                    "Absolute position movement requires explicit software position limits"
                )
            if not self.soft_limit_min <= self.target_position <= self.soft_limit_max:
                raise ConfigurationError(
                    "Absolute target position must be inside the explicit software limits"
                )
        if self.allow_e952_positive_escape:
            if self.distance is None:
                raise ConfigurationError("E952 escape mode only supports relative movement")
            if self.axis != 2:
                raise ConfigurationError("E952 escape mode is only allowed for axis 2")
            if self.distance <= 0:
                raise ConfigurationError("E952 escape mode only permits positive movement")
            if self.distance > MAX_E952_ESCAPE_DISTANCE:
                raise ConfigurationError(
                    f"E952 escape distance must not exceed {MAX_E952_ESCAPE_DISTANCE:g} units"
                )
            if self.speed > MAX_E952_ESCAPE_SPEED:
                raise ConfigurationError(
                    f"E952 escape speed must not exceed {MAX_E952_ESCAPE_SPEED:g} units/s"
                )
            if (
                self.acceleration > MAX_E952_ESCAPE_ACCELERATION
                or self.deceleration > MAX_E952_ESCAPE_ACCELERATION
            ):
                raise ConfigurationError(
                    "E952 escape acceleration/deceleration must not exceed "
                    f"{MAX_E952_ESCAPE_ACCELERATION:g} units/s^2"
                )
            if self.torque_limit_per_mille > MAX_E952_ESCAPE_TORQUE_PER_MILLE:
                raise ConfigurationError(
                    "E952 escape torque guard must not exceed "
                    f"{MAX_E952_ESCAPE_TORQUE_PER_MILLE} per mille"
                )
            if self.hold_seconds > MAX_E952_ESCAPE_HOLD_SECONDS:
                raise ConfigurationError(
                    f"E952 escape hold must not exceed {MAX_E952_ESCAPE_HOLD_SECONDS:g} seconds"
                )

    @property
    def effective_timeout_seconds(self) -> float:
        if self.distance is None:
            raise ConfigurationError(
                "Absolute movement timeout is resolved after the guarded preflight"
            )
        return self.timeout_for_distance(self.distance)

    def timeout_for_distance(self, distance: float) -> float:
        movement = float(distance)
        if not math.isfinite(movement) or not (
            0 < abs(movement) <= self.max_distance_counts
        ):
            raise ConfigurationError(
                f"Commissioning distance magnitude must be in "
                f"(0, {self.max_distance_counts:g}]"
            )
        minimum_timeout = abs(movement) / self.speed + 2.0
        timeout = (
            float(self.timeout_seconds)
            if self.timeout_seconds is not None
            else max(3.0, abs(movement) / self.speed + 5.0)
        )
        if timeout < minimum_timeout:
            raise ConfigurationError(
                f"Timeout {timeout:g} s is too short; use at least {minimum_timeout:g} s "
                "for this distance and speed"
            )
        if timeout > MAX_COMMISSIONING_TIMEOUT_SECONDS:
            raise ConfigurationError(
                f"Commissioning timeout must not exceed {MAX_COMMISSIONING_TIMEOUT_SECONDS:g} seconds; "
                "increase the speed or reduce the distance"
            )
        return timeout


@dataclass(frozen=True, slots=True)
class JogSample:
    phase: str
    elapsed_seconds: float
    axis_state: AxisState
    drive_state: DriveNodeState
    max_abs_torque_per_mille: int
    message: str = ""


@dataclass(frozen=True, slots=True)
class GuardedJogResult:
    request: JogRequest
    completed: bool
    stopped_by_user: bool
    failure: str | None
    cleanup_errors: tuple[str, ...]
    original_parameters: AxisMotionParameters | None
    before_axis: AxisState | None
    before_drive: DriveNodeState | None
    movement_axis: AxisState | None
    movement_drive: DriveNodeState | None
    after_axis: AxisState | None
    after_drive: DriveNodeState | None
    final_master_enabled: bool | None
    max_abs_torque_per_mille: int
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
        )

    @property
    def e952_active_after(self) -> bool:
        return self.after_drive is not None and is_known_e952_warning(self.after_drive)

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


SampleCallback = Callable[[JogSample], None]
FinishedCallback = Callable[[GuardedJogResult], None]


class _UserStop(RuntimeError):
    pass


class GuardedJogTask:
    """Background wrapper around :func:`execute_guarded_jog`."""

    def __init__(
        self,
        controller: ZMotionController,
        request: JogRequest,
        *,
        on_sample: SampleCallback | None = None,
        on_finished: FinishedCallback | None = None,
    ) -> None:
        self.controller = controller
        self.request = request
        self.on_sample = on_sample
        self.on_finished = on_finished
        self.result: GuardedJogResult | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            raise SafetyError("A guarded jog task is already running")
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name=f"lpmc-guarded-jog-axis-{self.request.axis}",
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
        self.result = execute_guarded_jog(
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


def execute_guarded_jog(
    controller: ZMotionController,
    request: JogRequest,
    *,
    stop_event: threading.Event | None = None,
    on_sample: SampleCallback | None = None,
) -> GuardedJogResult:
    """Execute one guarded relative CSP move and always return a diagnostic result.

    This is a best-effort commissioning guard, not a safety-rated motion function.
    Hardware emergency stop, limits, brakes, and mechanical protection remain mandatory.
    """

    started = time.monotonic()
    stop = stop_event or threading.Event()
    completed = False
    stopped_by_user = False
    failure: str | None = None
    cleanup_errors: list[str] = []
    original_parameters: AxisMotionParameters | None = None
    before_axis: AxisState | None = None
    before_drive: DriveNodeState | None = None
    movement_axis: AxisState | None = None
    movement_drive: DriveNodeState | None = None
    after_axis: AxisState | None = None
    after_drive: DriveNodeState | None = None
    final_master_enabled: bool | None = None
    max_abs_torque = 0
    writes_started = False
    movement_distance: float | None = None

    try:
        before_axis, before_drive, original_parameters = _preflight(controller, request)
        movement_distance = (
            request.target_position - before_axis.command_position
            if request.target_position is not None
            else request.distance
        )
        assert movement_distance is not None
        move_timeout = request.timeout_for_distance(movement_distance)
        _emit_sample(
            on_sample,
            "preflight",
            started,
            before_axis,
            before_drive,
            max_abs_torque,
            "Preflight passed",
        )

        writes_started = True
        controller.set_axis_motion_parameters(
            request.axis,
            AxisMotionParameters(
                units=original_parameters.units,
                speed=request.speed,
                acceleration=request.acceleration,
                deceleration=request.deceleration,
            ),
        )
        _raise_if_stopped(stop)
        controller.set_master_enabled(True)
        controller.set_axis_enabled(request.axis, True)

        enable_deadline = time.monotonic() + 1.5
        while True:
            _raise_if_stopped(stop)
            state, drive, torque = _read_checked_sample(
                controller,
                request,
                start_feedback=before_axis.feedback_position,
                maximum_displacement=max(2.0, abs(movement_distance) * 0.02),
            )
            max_abs_torque = max(max_abs_torque, torque)
            _emit_sample(
                on_sample,
                "enabling",
                started,
                state,
                drive,
                max_abs_torque,
                "Waiting for CiA 402 operation enabled",
            )
            operation_enabled = bool((drive.status_word or 0) & 0x04)
            if state.enabled and operation_enabled:
                break
            if time.monotonic() >= enable_deadline:
                raise SafetyError(
                    f"Axis {request.axis} did not reach operation enabled; "
                    f"statusword=0x{(drive.status_word or 0):04X}"
                )
            stop.wait(POLL_INTERVAL_SECONDS)

        if stop.wait(0.2):
            raise _UserStop("Stopped before movement")
        enabled_state, enabled_drive, torque = _read_checked_sample(
            controller,
            request,
            start_feedback=before_axis.feedback_position,
            maximum_displacement=max(2.0, abs(movement_distance) * 0.02),
        )
        max_abs_torque = max(max_abs_torque, torque)
        start_command = enabled_state.command_position
        target_command = (
            request.target_position
            if request.target_position is not None
            else start_command + movement_distance
        )
        movement_distance = target_command - start_command
        move_timeout = request.timeout_for_distance(movement_distance)
        margin = max(2.0, abs(movement_distance) * 0.05)
        software_minimum = (
            min(start_command, target_command)
            if request.soft_limit_min is None
            else request.soft_limit_min
        )
        software_maximum = (
            max(start_command, target_command)
            if request.soft_limit_max is None
            else request.soft_limit_max
        )
        if request.soft_limit_min is not None and not (
            software_minimum <= start_command <= software_maximum
        ):
            raise SafetyError(
                f"Axis {request.axis} command position changed outside explicit software limits "
                f"before movement: {start_command:g}"
            )
        if not software_minimum <= target_command <= software_maximum:
            raise SafetyError(
                f"Axis {request.axis} target {target_command:g} is outside explicit software "
                f"limits [{software_minimum:g}, {software_maximum:g}]"
            )

        controller.move_relative(
            request.axis,
            movement_distance,
            soft_limit_min=software_minimum,
            soft_limit_max=software_maximum,
        )
        move_deadline = time.monotonic() + move_timeout
        while True:
            _raise_if_stopped(stop)
            state, drive, torque = _read_checked_sample(
                controller,
                request,
                start_feedback=before_axis.feedback_position,
                maximum_displacement=abs(movement_distance) + margin,
            )
            max_abs_torque = max(max_abs_torque, torque)
            _emit_sample(
                on_sample,
                "moving",
                started,
                state,
                drive,
                max_abs_torque,
                f"Target command position {target_command:g}",
            )
            command_tolerance = max(0.01, abs(movement_distance) * 0.001)
            if state.idle and abs(state.command_position - target_command) <= command_tolerance:
                movement_axis = state
                movement_drive = drive
                break
            if time.monotonic() >= move_deadline:
                raise TimeoutError("Guarded commissioning movement timed out")
            stop.wait(POLL_INTERVAL_SECONDS)

        hold_deadline = time.monotonic() + request.hold_seconds
        while time.monotonic() < hold_deadline:
            _raise_if_stopped(stop)
            state, drive, torque = _read_checked_sample(
                controller,
                request,
                start_feedback=before_axis.feedback_position,
                maximum_displacement=abs(movement_distance) + margin,
            )
            max_abs_torque = max(max_abs_torque, torque)
            movement_axis = state
            movement_drive = drive
            _emit_sample(
                on_sample,
                "holding",
                started,
                state,
                drive,
                max_abs_torque,
                f"Holding for observation ({request.hold_seconds:g} s maximum)",
            )
            stop.wait(min(POLL_INTERVAL_SECONDS, max(0.0, hold_deadline - time.monotonic())))

        completed = True
    except _UserStop as exc:
        stopped_by_user = True
        failure = str(exc)
    except BaseException as exc:
        failure = f"{type(exc).__name__}: {exc}"
    finally:
        if writes_started:
            cleanup_errors.extend(_cleanup_jog(controller, request.axis, original_parameters))
            try:
                after_axis = controller.read_axis(request.axis)
            except BaseException as exc:
                cleanup_errors.append(f"read final axis: {type(exc).__name__}: {exc}")
            try:
                after_drive = controller.read_drive_node(request.axis)
            except BaseException as exc:
                cleanup_errors.append(f"read final drive: {type(exc).__name__}: {exc}")
            try:
                final_master_enabled = controller.master_enabled()
            except BaseException as exc:
                cleanup_errors.append(f"read final WDOG: {type(exc).__name__}: {exc}")
            if after_axis is not None and after_axis.enabled:
                cleanup_errors.append(f"unsafe final state: axis {request.axis} remains enabled")
            if final_master_enabled:
                cleanup_errors.append("unsafe final state: WDOG remains enabled")
            if after_axis is not None and after_drive is not None:
                _emit_sample(
                    on_sample,
                    "finished",
                    started,
                    after_axis,
                    after_drive,
                    max_abs_torque,
                    "Cleanup complete",
                )

    return GuardedJogResult(
        request=request,
        completed=completed,
        stopped_by_user=stopped_by_user,
        failure=failure,
        cleanup_errors=tuple(cleanup_errors),
        original_parameters=original_parameters,
        before_axis=before_axis,
        before_drive=before_drive,
        movement_axis=movement_axis,
        movement_drive=movement_drive,
        after_axis=after_axis,
        after_drive=after_drive,
        final_master_enabled=final_master_enabled,
        max_abs_torque_per_mille=max_abs_torque,
        elapsed_seconds=time.monotonic() - started,
    )


def force_safe_stop(
    controller: ZMotionController,
    axes: Iterable[int] = (0, 1, 2),
) -> tuple[str, ...]:
    """Best-effort software stop, disable, and WDOG-off sequence."""

    axis_list = tuple(int(axis) for axis in axes)
    errors: list[str] = []
    for axis in axis_list:
        try:
            controller.zero_torque(axis, disable=False)
        except BaseException as exc:
            errors.append(f"zero torque axis {axis}: {type(exc).__name__}: {exc}")
    for axis in axis_list:
        try:
            controller.stop_axis(axis, mode=2)
        except BaseException as exc:
            errors.append(f"stop axis {axis}: {type(exc).__name__}: {exc}")
    for axis in axis_list:
        try:
            controller.set_axis_enabled(axis, False)
        except BaseException as exc:
            errors.append(f"disable axis {axis}: {type(exc).__name__}: {exc}")
    try:
        controller.set_master_enabled(False)
    except BaseException as exc:
        errors.append(f"WDOG off: {type(exc).__name__}: {exc}")
    return tuple(errors)


def _preflight(
    controller: ZMotionController,
    request: JogRequest,
) -> tuple[AxisState, DriveNodeState, AxisMotionParameters]:
    bus = controller.read_bus_state(slot=0, expected_nodes=3)
    if bus.node_count != 3:
        raise SafetyError(f"Expected 3 EtherCAT nodes, got {bus.node_count}")
    bad_nodes = [
        node.node
        for node in bus.nodes[:3]
        if not node.exists or node.communication_error or node.node_error or node.read_error
    ]
    if bad_nodes:
        raise SafetyError(f"EtherCAT preflight failed for nodes {bad_nodes}")

    axes = controller.read_axes((0, 1, 2))
    enabled = [state.axis for state in axes if state.enabled]
    if enabled:
        raise SafetyError(f"All axes must start disabled; enabled axes: {enabled}")
    state = axes[request.axis]
    if state.axis_type != 65 or state.axis_address != request.axis + 1 or state.drive_profile != 30:
        raise SafetyError(
            f"Axis {request.axis} mapping mismatch: ATYPE={state.axis_type}, "
            f"AXIS_ADDRESS={state.axis_address}, DRIVE_PROFILE={state.drive_profile}"
        )
    if not state.idle or state.status_word != 0:
        raise SafetyError(
            f"Axis {request.axis} must start idle without controller errors; "
            f"idle={state.idle}, AXISSTATUS=0x{state.status_word:X}"
        )
    if not math.isfinite(state.command_position) or not math.isfinite(state.feedback_position):
        raise SafetyError("Axis command/feedback position is not finite")
    if request.soft_limit_min is not None and request.soft_limit_max is not None:
        if request.target_position is not None and not (
            request.soft_limit_min <= state.command_position <= request.soft_limit_max
        ):
            raise SafetyError(
                f"Axis {request.axis} current command position {state.command_position:g} is "
                "outside the explicit software limits "
                f"[{request.soft_limit_min:g}, {request.soft_limit_max:g}]"
            )
        target = (
            request.target_position
            if request.target_position is not None
            else state.command_position + request.distance
        )
        assert target is not None
        if not request.soft_limit_min <= target <= request.soft_limit_max:
            raise SafetyError(
                f"Axis {request.axis} target {target:g} is outside explicit software limits "
                f"[{request.soft_limit_min:g}, {request.soft_limit_max:g}]"
            )
    if controller.master_enabled():
        raise SafetyError("WDOG must start at 0 for commissioning")

    drive = controller.read_drive_node(request.axis)
    _require_drive_healthy(
        request.axis,
        drive,
        allow_e952_positive_escape=request.allow_e952_positive_escape,
        require_e952_input_active=request.allow_e952_positive_escape,
    )
    if drive.mode_display != 8:
        raise SafetyError(
            f"Drive node {request.axis} must report CSP mode 8, got {drive.mode_display}"
        )
    parameters = controller.read_axis_motion_parameters(request.axis)
    if not math.isclose(parameters.units, 1.0, rel_tol=0.0, abs_tol=1e-6):
        raise SafetyError(
            f"Axis {request.axis} UNITS must remain 1 for count-based commissioning, "
            f"got {parameters.units:g}"
        )
    return state, drive, parameters


def _read_checked_sample(
    controller: ZMotionController,
    request: JogRequest,
    *,
    start_feedback: float,
    maximum_displacement: float,
) -> tuple[AxisState, DriveNodeState, int]:
    state = controller.read_axis(request.axis)
    drive = controller.read_drive_node(request.axis)
    if state.status_word != 0:
        raise SafetyError(f"Axis {request.axis} AXISSTATUS became 0x{state.status_word:X}")
    _require_drive_healthy(
        request.axis,
        drive,
        allow_e952_positive_escape=request.allow_e952_positive_escape,
    )
    if drive.mode_display != 8:
        raise SafetyError(f"Drive node {request.axis} left CSP mode: {drive.mode_display}")
    torque = drive.actual_torque_per_mille
    if torque is None:
        raise SafetyError("Actual torque feedback is unavailable")
    absolute_torque = abs(torque)
    if absolute_torque > request.torque_limit_per_mille:
        raise SafetyError(
            f"Actual torque {torque} per mille exceeds guard "
            f"{request.torque_limit_per_mille} per mille"
        )
    displacement = abs(state.feedback_position - start_feedback)
    if displacement > maximum_displacement:
        raise SafetyError(
            f"Feedback displacement {displacement:g} exceeds guard {maximum_displacement:g} units"
        )
    return state, drive, absolute_torque


def is_known_e952_warning(drive: DriveNodeState) -> bool:
    return (
        drive.standard_error_code == KNOWN_E952_STANDARD_ERROR
        and drive.manufacturer_fault_code == KNOWN_E952_MANUFACTURER_ERROR
    )


def _require_drive_healthy(
    axis: int,
    drive: DriveNodeState,
    *,
    allow_e952_positive_escape: bool = False,
    require_e952_input_active: bool = False,
) -> None:
    node = drive.bus_node
    if not node.exists or node.communication_error or node.node_error or node.read_error:
        raise SafetyError(f"Drive node {axis} EtherCAT state is not healthy")
    if drive.read_errors:
        raise SafetyError(f"Drive node {axis} SDO read failed: {drive.read_errors}")
    if not drive.standard_error_code and not drive.manufacturer_fault_code:
        return
    if allow_e952_positive_escape and axis == 2 and is_known_e952_warning(drive):
        if (
            require_e952_input_active
            and drive.digital_input_electrical_status != KNOWN_E952_ACTIVE_DI_STATUS
        ):
            raise SafetyError(
                "Axis 2 E952 code is present but DI electrical status is not the expected "
                f"{KNOWN_E952_ACTIVE_DI_STATUS}"
            )
        return
    if drive.standard_error_code or drive.manufacturer_fault_code:
        raise SafetyError(
            f"Drive node {axis} has an active error/warning: "
            f"0x603F=0x{(drive.standard_error_code or 0):X}, "
            f"0x203F=0x{(drive.manufacturer_fault_code or 0):X}"
        )


def _cleanup_jog(
    controller: ZMotionController,
    axis: int,
    original_parameters: AxisMotionParameters | None,
) -> tuple[str, ...]:
    errors: list[str] = []
    for name, action in (
        ("stop", lambda: controller.stop_axis(axis, mode=2)),
        ("disable", lambda: controller.set_axis_enabled(axis, False)),
        ("WDOG off", lambda: controller.set_master_enabled(False)),
    ):
        try:
            action()
        except BaseException as exc:
            errors.append(f"{name}: {type(exc).__name__}: {exc}")
    if original_parameters is not None:
        try:
            controller.set_axis_motion_parameters(axis, original_parameters)
        except BaseException as exc:
            errors.append(f"restore parameters: {type(exc).__name__}: {exc}")
    return tuple(errors)


def _raise_if_stopped(stop_event: threading.Event) -> None:
    if stop_event.is_set():
        raise _UserStop("Stopped by user")


def _emit_sample(
    callback: SampleCallback | None,
    phase: str,
    started: float,
    state: AxisState,
    drive: DriveNodeState,
    max_abs_torque: int,
    message: str,
) -> None:
    if callback is None:
        return
    try:
        callback(
            JogSample(
                phase=phase,
                elapsed_seconds=time.monotonic() - started,
                axis_state=state,
                drive_state=drive,
                max_abs_torque_per_mille=max_abs_torque,
                message=message,
            )
        )
    except Exception:
        pass
