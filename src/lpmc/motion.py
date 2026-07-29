from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable

from .controller import ZMotionController
from .errors import ConfigurationError, SafetyError


class GuardStopReason(str, Enum):
    TIMEOUT = "timeout"
    POSITION_LIMIT = "position_limit"
    USER_STOP = "user_stop"
    API_ERROR = "api_error"


@dataclass(frozen=True, slots=True)
class TorqueGuardResult:
    reason: GuardStopReason
    message: str


class TorqueGuard:
    """Best-effort PC-side timer and position guard for short CST commissioning steps.

    This is not a safety-rated watchdog. A controller-side watchdog, hard limits,
    emergency stop, and mechanical protection remain mandatory.
    """

    def __init__(
        self,
        controller: ZMotionController,
        *,
        axis: int,
        target_per_mille: int,
        max_abs_per_mille: int,
        duration_s: float,
        position_min: float,
        position_max: float,
        poll_interval_s: float = 0.05,
        on_stopped: Callable[[TorqueGuardResult], None] | None = None,
    ) -> None:
        if not 0.05 <= float(duration_s) <= 30.0:
            raise ConfigurationError("Guarded torque duration must be between 0.05 and 30 seconds")
        if float(position_min) >= float(position_max):
            raise ConfigurationError("Torque guard position minimum must be below maximum")
        if abs(int(target_per_mille)) > int(max_abs_per_mille):
            raise SafetyError("Torque target exceeds the guard software limit")
        self.controller = controller
        self.axis = int(axis)
        self.target_per_mille = int(target_per_mille)
        self.max_abs_per_mille = int(max_abs_per_mille)
        self.duration_s = float(duration_s)
        self.position_min = float(position_min)
        self.position_max = float(position_max)
        self.poll_interval_s = max(0.02, float(poll_interval_s))
        self.on_stopped = on_stopped
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            raise SafetyError(f"Axis {self.axis} already has a running torque guard")
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name=f"lpmc-torque-guard-axis-{self.axis}",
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
        result = TorqueGuardResult(GuardStopReason.API_ERROR, "Torque guard did not start")
        try:
            state = self.controller.read_axis(self.axis)
            if not self.position_min <= state.feedback_position <= self.position_max:
                raise SafetyError(
                    f"Axis {self.axis} starts outside torque guard bounds "
                    f"[{self.position_min}, {self.position_max}]"
                )
            if self._stop_event.is_set():
                result = TorqueGuardResult(GuardStopReason.USER_STOP, "Stopped before torque was applied")
                return
            self.controller.set_torque_per_mille(
                self.axis,
                self.target_per_mille,
                max_abs_per_mille=self.max_abs_per_mille,
            )
            deadline = time.monotonic() + self.duration_s
            while True:
                if self._stop_event.wait(self.poll_interval_s):
                    result = TorqueGuardResult(GuardStopReason.USER_STOP, "Stopped by user")
                    break
                position = self.controller.read_axis(self.axis).feedback_position
                if not self.position_min <= position <= self.position_max:
                    result = TorqueGuardResult(
                        GuardStopReason.POSITION_LIMIT,
                        f"Feedback position {position} crossed torque guard bounds",
                    )
                    break
                if time.monotonic() >= deadline:
                    result = TorqueGuardResult(GuardStopReason.TIMEOUT, "Configured torque duration elapsed")
                    break
        except Exception as exc:
            result = TorqueGuardResult(GuardStopReason.API_ERROR, str(exc))
        finally:
            try:
                self.controller.zero_torque(self.axis, disable=True)
            except Exception as exc:
                result = TorqueGuardResult(
                    GuardStopReason.API_ERROR,
                    f"{result.message}; torque zero/disable failed: {exc}",
                )
            if self.on_stopped is not None:
                self.on_stopped(result)
