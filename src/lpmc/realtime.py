from __future__ import annotations

import math
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from queue import Empty, Full, Queue
from typing import Iterable

from .controller import ZMotionController
from .errors import SafetyError
from .models import AxisKinematics, TorqueReading


@dataclass(frozen=True, slots=True)
class TorqueFrame:
    monotonic_seconds: float
    readings: dict[int, TorqueReading]
    kinematics: dict[int, AxisKinematics] = field(default_factory=dict)
    estimated_feedback_speed_counts_s: dict[int, float] = field(default_factory=dict)
    feedback_acceleration_counts_s2: dict[int, float] = field(default_factory=dict)
    error: str | None = None
    sequence: int = 0
    read_duration_seconds: float = 0.0


def symmetric_plot_scale(values: Iterable[float], *, minimum: float) -> float:
    """Return an adaptive symmetric chart scale with a non-zero floor."""
    finite = [abs(float(value)) for value in values if math.isfinite(float(value))]
    return max(float(minimum), max(finite, default=0.0) * 1.2)


def torque_plot_scale(values: Iterable[float], *, minimum_nm: float = 0.005) -> float:
    """Return a symmetric chart scale that still reveals small SV630N changes."""
    return symmetric_plot_scale(values, minimum=minimum_nm)


class AccelerationEstimator:
    """Derive acceleration from supplied speed samples with a low-pass filter.

    This generic helper remains public for callers that already have a suitable
    speed signal.  The UI sampler intentionally does not feed raw ECI3428
    MSPEED into it; PositionMotionEstimator first derives a display speed from
    MPOS to reject the old controller's standstill quantization.
    """

    def __init__(self, *, alpha: float = 0.25) -> None:
        if not 0.0 < float(alpha) <= 1.0:
            raise ValueError("Acceleration filter alpha must be in (0, 1]")
        self.alpha = float(alpha)
        self._previous: dict[int, tuple[float, float]] = {}
        self._filtered: dict[int, float] = {}

    def reset(self) -> None:
        self._previous.clear()
        self._filtered.clear()

    def update(
        self,
        timestamp: float,
        kinematics: dict[int, AxisKinematics],
    ) -> dict[int, float]:
        accelerations: dict[int, float] = {}
        for axis, feedback in kinematics.items():
            if not math.isfinite(feedback.feedback_speed):
                self._previous.pop(axis, None)
                self._filtered.pop(axis, None)
                accelerations[axis] = 0.0
                continue
            previous = self._previous.get(axis)
            acceleration = 0.0
            if previous is not None:
                previous_timestamp, previous_speed = previous
                delta_seconds = float(timestamp) - previous_timestamp
                if delta_seconds > 0.0:
                    raw = (feedback.feedback_speed - previous_speed) / delta_seconds
                    old_filtered = self._filtered.get(axis, raw)
                    acceleration = self.alpha * raw + (1.0 - self.alpha) * old_filtered
            if not math.isfinite(acceleration):
                acceleration = 0.0
            accelerations[axis] = acceleration
            self._previous[axis] = (float(timestamp), feedback.feedback_speed)
            if previous is not None:
                self._filtered[axis] = acceleration
        return accelerations


class PositionMotionEstimator:
    """Estimate display speed and acceleration from a rolling MPOS window.

    Raw MSPEED remains available in ``TorqueFrame.kinematics`` for diagnostics.
    Display motion is derived from encoder position so an alternating, quantized
    standstill MSPEED value cannot masquerade as real forward/reverse movement.
    """

    def __init__(
        self,
        *,
        window_seconds: float = 0.2,
        position_deadband_counts: float = 2.0,
        speed_alpha: float = 0.25,
        acceleration_alpha: float = 0.25,
    ) -> None:
        if not 0.02 <= float(window_seconds) <= 2.0:
            raise ValueError("Motion estimate window must be in [0.02, 2.0] seconds")
        if not math.isfinite(float(position_deadband_counts)) or float(
            position_deadband_counts
        ) < 0.0:
            raise ValueError("Position deadband must be finite and non-negative")
        if not 0.0 < float(speed_alpha) <= 1.0:
            raise ValueError("Speed filter alpha must be in (0, 1]")
        if not 0.0 < float(acceleration_alpha) <= 1.0:
            raise ValueError("Acceleration filter alpha must be in (0, 1]")
        self.window_seconds = float(window_seconds)
        self.position_deadband_counts = float(position_deadband_counts)
        self.speed_alpha = float(speed_alpha)
        self.acceleration_alpha = float(acceleration_alpha)
        self._position_history: dict[int, deque[tuple[float, float]]] = {}
        self._filtered_speed: dict[int, float] = {}
        self._previous_speed: dict[int, tuple[float, float]] = {}
        self._filtered_acceleration: dict[int, float] = {}

    def reset(self) -> None:
        self._position_history.clear()
        self._filtered_speed.clear()
        self._previous_speed.clear()
        self._filtered_acceleration.clear()

    def _reset_axis(self, axis: int) -> None:
        self._position_history.pop(axis, None)
        self._filtered_speed.pop(axis, None)
        self._previous_speed.pop(axis, None)
        self._filtered_acceleration.pop(axis, None)

    def update(
        self,
        timestamp: float,
        kinematics: dict[int, AxisKinematics],
    ) -> tuple[dict[int, float], dict[int, float]]:
        speeds: dict[int, float] = {}
        accelerations: dict[int, float] = {}
        timestamp = float(timestamp)
        if not math.isfinite(timestamp):
            self.reset()
            return (
                {axis: 0.0 for axis in kinematics},
                {axis: 0.0 for axis in kinematics},
            )

        for axis, feedback in kinematics.items():
            position = float(feedback.feedback_position)
            history = self._position_history.setdefault(axis, deque())
            if not math.isfinite(position) or (
                history and timestamp <= history[-1][0]
            ):
                self._reset_axis(axis)
                history = self._position_history.setdefault(axis, deque())
            if not math.isfinite(position):
                speeds[axis] = 0.0
                accelerations[axis] = 0.0
                continue

            history.append((timestamp, position))
            cutoff = timestamp - self.window_seconds
            # Retain at most one point immediately before the window boundary.
            while len(history) > 2 and history[1][0] <= cutoff:
                history.popleft()

            oldest_timestamp, oldest_position = history[0]
            elapsed = timestamp - oldest_timestamp
            position_span = max(value for _, value in history) - min(
                value for _, value in history
            )
            stationary = (
                len(history) < 2
                or elapsed <= 0.0
                or position_span <= self.position_deadband_counts
            )

            if stationary:
                filtered_speed = 0.0
            else:
                raw_speed = (position - oldest_position) / elapsed
                previous_filtered = self._filtered_speed.get(axis, 0.0)
                filtered_speed = (
                    self.speed_alpha * raw_speed
                    + (1.0 - self.speed_alpha) * previous_filtered
                )
                if not math.isfinite(filtered_speed):
                    filtered_speed = 0.0

            previous_speed = self._previous_speed.get(axis)
            acceleration = 0.0
            if not stationary and previous_speed is not None:
                previous_timestamp, previous_value = previous_speed
                delta_seconds = timestamp - previous_timestamp
                if delta_seconds > 0.0:
                    raw_acceleration = (
                        filtered_speed - previous_value
                    ) / delta_seconds
                    previous_filtered_acceleration = (
                        self._filtered_acceleration.get(axis, 0.0)
                    )
                    acceleration = (
                        self.acceleration_alpha * raw_acceleration
                        + (1.0 - self.acceleration_alpha)
                        * previous_filtered_acceleration
                    )
            if not math.isfinite(acceleration):
                acceleration = 0.0

            if stationary:
                self._filtered_acceleration[axis] = 0.0
            else:
                self._filtered_acceleration[axis] = acceleration
            self._filtered_speed[axis] = filtered_speed
            self._previous_speed[axis] = (timestamp, filtered_speed)
            speeds[axis] = filtered_speed
            accelerations[axis] = acceleration

        return speeds, accelerations


class TorqueSampler:
    """Bounded, read-only XYZ torque/kinematics sampler for the 50 Hz UI path."""

    def __init__(
        self,
        controller: ZMotionController,
        axes: Iterable[int],
        rated_torque_nm: dict[int, float | None],
        *,
        interval_seconds: float = 0.02,
        queue_size: int = 32,
    ) -> None:
        if not 0.01 <= float(interval_seconds) <= 1.0:
            raise ValueError("Torque sample interval must be in [0.01, 1.0] seconds")
        self.controller = controller
        self.axes = tuple(int(axis) for axis in axes)
        self.rated_torque_nm = dict(rated_torque_nm)
        self.interval_seconds = float(interval_seconds)
        self._frames: Queue[TorqueFrame] = Queue(maxsize=max(2, int(queue_size)))
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._sequence = 0
        self._motion_estimator = PositionMotionEstimator()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            raise SafetyError("Torque sampler is already running")
        self._stop_event.clear()
        self._sequence = 0
        self._motion_estimator.reset()
        self._thread = threading.Thread(target=self._run, name="lpmc-torque-sampler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def join(self, timeout: float | None = None) -> None:
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def drain(self) -> tuple[TorqueFrame, ...]:
        frames: list[TorqueFrame] = []
        while True:
            try:
                frames.append(self._frames.get_nowait())
            except Empty:
                return tuple(frames)

    def _run(self) -> None:
        next_sample = time.monotonic()
        while not self._stop_event.is_set():
            timestamp = time.monotonic()
            self._sequence += 1
            try:
                readings = self.controller.read_drive_torques(self.axes, self.rated_torque_nm)
                kinematics = self.controller.read_axis_kinematics(self.axes)
                estimated_speeds, accelerations = self._motion_estimator.update(
                    timestamp, kinematics
                )
                frame = TorqueFrame(
                    timestamp,
                    readings,
                    kinematics=kinematics,
                    estimated_feedback_speed_counts_s=estimated_speeds,
                    feedback_acceleration_counts_s2=accelerations,
                    sequence=self._sequence,
                    read_duration_seconds=time.monotonic() - timestamp,
                )
            except BaseException as exc:
                self._motion_estimator.reset()
                frame = TorqueFrame(
                    timestamp,
                    {},
                    error=f"{type(exc).__name__}: {exc}",
                    sequence=self._sequence,
                    read_duration_seconds=time.monotonic() - timestamp,
                )
            self._put_latest(frame)
            next_sample += self.interval_seconds
            delay = next_sample - time.monotonic()
            if delay < -self.interval_seconds:
                next_sample = time.monotonic()
                delay = 0.0
            self._stop_event.wait(max(0.0, delay))

    def _put_latest(self, frame: TorqueFrame) -> None:
        try:
            self._frames.put_nowait(frame)
            return
        except Full:
            pass
        try:
            self._frames.get_nowait()
        except Empty:
            pass
        try:
            self._frames.put_nowait(frame)
        except Full:
            pass
