from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum


class AxisType(IntEnum):
    VIRTUAL = 0
    ETHERCAT_CSP = 65
    ETHERCAT_CSV = 66
    ETHERCAT_CST = 67


@dataclass(frozen=True, slots=True)
class BusNodeState:
    slot: int
    node: int
    raw_status: int
    exists: bool
    communication_error: bool
    node_error: bool
    vendor_id: int | None = None
    product_code: int | None = None
    revision: int | None = None
    alias: int | None = None
    read_error: str | None = None


@dataclass(frozen=True, slots=True)
class BusState:
    slot: int
    initialized: bool | None
    node_count: int | None
    nodes: tuple[BusNodeState, ...]
    initialization_error: str | None = None
    node_count_error: str | None = None


@dataclass(frozen=True, slots=True)
class EtherCATInitializationReport:
    """Outcome of an idempotent, disabled-axis EtherCAT preparation."""

    already_ready: bool
    slot: int
    node_count: int
    elapsed_seconds: float
    phases: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DriveNodeState:
    """Read-only CiA 402 diagnostics addressed by EtherCAT slot and node."""

    slot: int
    node: int
    bus_node: BusNodeState
    status_word: int | None = None
    standard_error_code: int | None = None
    mode_display: int | None = None
    manufacturer_fault_code: int | None = None
    digital_input_electrical_status: int | None = None
    actual_position: int | None = None
    actual_velocity: int | None = None
    actual_torque_per_mille: int | None = None
    read_errors: tuple[str, ...] = ()

    @property
    def actual_torque_percent(self) -> float | None:
        if self.actual_torque_per_mille is None:
            return None
        return self.actual_torque_per_mille / 10.0


class SdoType(IntEnum):
    BOOL = 1
    INT8 = 2
    INT16 = 3
    INT32 = 4
    UINT8 = 5
    UINT16 = 6
    UINT32 = 7


@dataclass(frozen=True, slots=True)
class ControllerInfo:
    model: str
    firmware: str
    controller_id: str


@dataclass(frozen=True, slots=True)
class SystemSpecification:
    max_virtual_axes: int
    max_motor_axes: int
    digital_inputs: int
    digital_outputs: int
    analog_inputs: int
    analog_outputs: int


@dataclass(frozen=True, slots=True)
class TorqueReading:
    per_mille: int
    percent: float
    newton_metre: float | None


@dataclass(frozen=True, slots=True)
class TorqueAxisConfiguration:
    """Runtime values changed while an axis is temporarily commissioned in CST."""

    axis_type: int
    drive_profile: int
    max_profile_velocity_raw: int
    internal_positive_speed_limit_rpm: int
    internal_negative_speed_limit_rpm: int
    max_torque_per_mille: int
    positive_torque_limit_per_mille: int
    negative_torque_limit_per_mille: int
    controller_max_drive_torque_per_mille: int


@dataclass(frozen=True, slots=True)
class AxisMotionParameters:
    units: float
    speed: float
    acceleration: float
    deceleration: float


@dataclass(frozen=True, slots=True)
class AxisKinematics:
    """Lightweight actual motion feedback used by the realtime charts."""

    axis: int
    feedback_position: float
    feedback_speed: float


@dataclass(frozen=True, slots=True)
class AxisState:
    axis: int
    axis_type: int
    axis_address: int
    enabled: bool
    idle: bool
    command_position: float
    feedback_position: float
    feedback_speed: float
    status_word: int
    drive_profile: int
    torque: TorqueReading | None
    torque_error: str | None = None
