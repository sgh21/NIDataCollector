from __future__ import annotations

import math
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .errors import ConfigurationError


_CONFIRMED_AXIS_MAPPING = {
    0: ("X", "X+"),
    1: ("Y", "Y+"),
    2: ("Z", "Z+"),
}


@dataclass(frozen=True, slots=True)
class AxisConfig:
    axis: int
    name: str
    positive_direction: str | None = None
    mapping_confirmed: bool = False
    rated_torque_nm: float | None = None
    units: float | None = None
    counts_per_mm: float | None = None
    command_counts_per_motor_revolution: float | None = None
    soft_limit_min: float | None = None
    soft_limit_max: float | None = None

    @property
    def selector_label(self) -> str:
        direction = "" if self.positive_direction is None else f" / {self.positive_direction}"
        return f"{self.axis} - {self.name}{direction}"

    def direction_label(self, sign: int) -> str:
        if sign == 0:
            raise ValueError("direction sign cannot be zero")
        if sign > 0 and self.positive_direction is not None:
            return self.positive_direction
        return f"{self.name}{'+' if sign > 0 else '-'}"


@dataclass(frozen=True, slots=True)
class EtherCATConfig:
    slot: int
    auto_initialize_on_control_connect: bool
    expected_node_count: int
    vendor_id: int
    product_code: int
    revision: int
    axis_type: int
    drive_profile: int
    scan_timeout_seconds: float
    operational_timeout_seconds: float
    poll_interval_seconds: float


@dataclass(frozen=True, slots=True)
class TorqueDefaults:
    """Operator-visible constant-torque CST presets; these are not hard limits."""

    target_percent: float
    max_actual_percent: float
    ramp_percent_per_second: float
    torque_fall_percent_per_second: float
    hold_seconds: float
    max_displacement_mm: float
    max_speed_mm_per_second: float


@dataclass(frozen=True, slots=True)
class PositionLimits:
    """Physical hard limits shared by the formal UI and physical-unit example."""

    max_step_mm: float
    max_speed_mm_per_second: float
    max_acceleration_mm_per_second2: float


@dataclass(frozen=True, slots=True)
class MachineConfig:
    ip: str
    axes: tuple[int, ...]
    axis_mapping_confirmed: bool
    poll_interval_ms: int
    axis_config: dict[int, AxisConfig]
    ethercat: EtherCATConfig
    position_limits: PositionLimits
    torque_defaults: TorqueDefaults

    @classmethod
    def load(cls, path: Path) -> "MachineConfig":
        with path.open("rb") as stream:
            raw = tomllib.load(stream)

        controller = raw.get("controller", {})
        axes = tuple(int(axis) for axis in controller.get("axes", [0, 1, 2]))
        axis_mapping_confirmed = _required_bool(
            controller.get("axis_mapping_confirmed", False),
            "controller.axis_mapping_confirmed",
        )
        axis_sections = raw.get("axes", {})
        ethercat_values = raw.get("ethercat", {})
        position_limit_values = raw.get("position_limits", {})
        torque_default_values = raw.get("torque_defaults", {})
        configs: dict[int, AxisConfig] = {}
        for axis in axes:
            values = axis_sections.get(str(axis), {})
            configs[axis] = AxisConfig(
                axis=axis,
                name=str(values.get("name", f"Axis {axis}")),
                positive_direction=_optional_string(values.get("positive_direction")),
                mapping_confirmed=_required_bool(
                    values.get("mapping_confirmed", False),
                    f"axes.{axis}.mapping_confirmed",
                ),
                rated_torque_nm=_optional_float(values.get("rated_torque_nm")),
                units=_optional_float(values.get("units")),
                counts_per_mm=_optional_float(values.get("counts_per_mm")),
                command_counts_per_motor_revolution=_optional_float(
                    values.get("command_counts_per_motor_revolution")
                ),
                soft_limit_min=_optional_float(values.get("soft_limit_min")),
                soft_limit_max=_optional_float(values.get("soft_limit_max")),
            )

        config = cls(
            ip=str(controller.get("ip", "192.168.0.11")),
            axes=axes,
            axis_mapping_confirmed=axis_mapping_confirmed,
            poll_interval_ms=max(100, int(raw.get("ui", {}).get("poll_interval_ms", 500))),
            axis_config=configs,
            ethercat=EtherCATConfig(
                slot=int(ethercat_values.get("slot", 0)),
                auto_initialize_on_control_connect=_required_bool(
                    ethercat_values.get("auto_initialize_on_control_connect", False),
                    "ethercat.auto_initialize_on_control_connect",
                ),
                expected_node_count=int(ethercat_values.get("expected_node_count", len(axes))),
                vendor_id=int(ethercat_values.get("vendor_id", 0)),
                product_code=int(ethercat_values.get("product_code", 0)),
                revision=int(ethercat_values.get("revision", 0)),
                axis_type=int(ethercat_values.get("axis_type", 65)),
                drive_profile=int(ethercat_values.get("drive_profile", 30)),
                scan_timeout_seconds=float(ethercat_values.get("scan_timeout_seconds", 8.0)),
                operational_timeout_seconds=float(
                    ethercat_values.get("operational_timeout_seconds", 5.0)
                ),
                poll_interval_seconds=float(ethercat_values.get("poll_interval_seconds", 0.1)),
            ),
            position_limits=PositionLimits(
                max_step_mm=float(position_limit_values.get("max_step_mm", 50.0)),
                max_speed_mm_per_second=float(
                    position_limit_values.get("max_speed_mm_per_second", 5.0)
                ),
                max_acceleration_mm_per_second2=float(
                    position_limit_values.get("max_acceleration_mm_per_second2", 50.0)
                ),
            ),
            torque_defaults=TorqueDefaults(
                target_percent=float(torque_default_values.get("target_percent", 20.0)),
                max_actual_percent=float(
                    torque_default_values.get("max_actual_percent", 50.0)
                ),
                ramp_percent_per_second=float(
                    torque_default_values.get("ramp_percent_per_second", 5.0)
                ),
                torque_fall_percent_per_second=float(
                    torque_default_values.get("torque_fall_percent_per_second", 100.0)
                ),
                hold_seconds=float(
                    torque_default_values.get(
                        "hold_seconds",
                        torque_default_values.get("duration_seconds", 8.0),
                    )
                ),
                max_displacement_mm=float(
                    torque_default_values.get("max_displacement_mm", 5.0)
                ),
                max_speed_mm_per_second=float(
                    torque_default_values.get("max_speed_mm_per_second", 20.0)
                ),
            ),
        )
        config._validate()
        return config

    def _validate(self) -> None:
        if not self.axes:
            raise ConfigurationError("controller.axes cannot be empty")
        if len(set(self.axes)) != len(self.axes):
            raise ConfigurationError("controller.axes contains duplicate axis numbers")
        bus = self.ethercat
        if bus.slot < 0:
            raise ConfigurationError("ethercat.slot must be non-negative")
        if bus.expected_node_count != len(self.axes):
            raise ConfigurationError(
                "ethercat.expected_node_count must match the configured controller axes"
            )
        if min(bus.vendor_id, bus.product_code, bus.revision) <= 0:
            raise ConfigurationError("ethercat node identity values must be positive")
        if bus.axis_type != 65:
            raise ConfigurationError("automatic control connection requires EtherCAT CSP ATYPE 65")
        if bus.drive_profile < 30:
            raise ConfigurationError("ethercat.drive_profile must be at least 30")
        if bus.scan_timeout_seconds <= 0 or bus.operational_timeout_seconds <= 0:
            raise ConfigurationError("ethercat timeouts must be positive")
        if not 0.01 <= bus.poll_interval_seconds <= 1.0:
            raise ConfigurationError("ethercat.poll_interval_seconds must be in [0.01, 1.0]")
        position = self.position_limits
        position_values = (
            position.max_step_mm,
            position.max_speed_mm_per_second,
            position.max_acceleration_mm_per_second2,
        )
        if not all(math.isfinite(value) for value in position_values):
            raise ConfigurationError("position_limits values must be finite")
        if not 0.001 <= position.max_step_mm <= 50.0:
            raise ConfigurationError("position_limits.max_step_mm must be in [0.001, 50]")
        if not 0.001 <= position.max_speed_mm_per_second <= 5.0:
            raise ConfigurationError(
                "position_limits.max_speed_mm_per_second must be in [0.001, 5]"
            )
        if not 0.001 <= position.max_acceleration_mm_per_second2 <= 50.0:
            raise ConfigurationError(
                "position_limits.max_acceleration_mm_per_second2 must be in [0.001, 50]"
            )
        torque = self.torque_defaults
        torque_values = (
            torque.target_percent,
            torque.max_actual_percent,
            torque.ramp_percent_per_second,
            torque.torque_fall_percent_per_second,
            torque.hold_seconds,
            torque.max_displacement_mm,
            torque.max_speed_mm_per_second,
        )
        if not all(math.isfinite(value) for value in torque_values):
            raise ConfigurationError("torque_defaults values must be finite")
        if not 0.1 <= torque.target_percent <= 100.0:
            raise ConfigurationError("torque_defaults.target_percent must be in [0.1, 100]")
        if not torque.target_percent <= torque.max_actual_percent <= 100.0:
            raise ConfigurationError(
                "torque_defaults.max_actual_percent must cover the target and not exceed 100"
            )
        if not 0.1 <= torque.ramp_percent_per_second <= 100.0:
            raise ConfigurationError(
                "torque_defaults.ramp_percent_per_second must be in [0.1, 100]"
            )
        if not torque.ramp_percent_per_second <= torque.torque_fall_percent_per_second <= 100.0:
            raise ConfigurationError(
                "torque_defaults.torque_fall_percent_per_second must cover the rise rate and not exceed 100"
            )
        probe_percent = min(torque.target_percent, 1.0)
        rise_seconds = (
            1.5
            * max(0.0, torque.target_percent - probe_percent)
            / torque.ramp_percent_per_second
        )
        unload_seconds = (
            1.5 * torque.target_percent / torque.torque_fall_percent_per_second
        )
        if rise_seconds > 30.0 or unload_seconds > 30.0:
            raise ConfigurationError(
                "torque_defaults ramp or unload profile exceeds the 30 s profile limit"
            )
        if not 0.1 <= torque.hold_seconds <= 30.0:
            raise ConfigurationError("torque_defaults.hold_seconds must be in [0.1, 30]")
        if not 0.0005 <= torque.max_displacement_mm <= 50.0:
            raise ConfigurationError(
                "torque_defaults.max_displacement_mm must be in [0.0005, 50]"
            )
        if not 0.0005 <= torque.max_speed_mm_per_second <= 20.0:
            raise ConfigurationError(
                "torque_defaults.max_speed_mm_per_second must be in [0.0005, 20]"
            )
        if not self.axis_mapping_confirmed:
            return
        if self.axes != tuple(_CONFIRMED_AXIS_MAPPING):
            raise ConfigurationError(
                "confirmed axis mapping requires controller.axes = [0, 1, 2]"
            )
        for axis, (expected_name, expected_positive_direction) in _CONFIRMED_AXIS_MAPPING.items():
            axis_config = self.axis_config[axis]
            if not axis_config.mapping_confirmed:
                raise ConfigurationError(
                    f"axes.{axis}.mapping_confirmed must be true when the global mapping is confirmed"
                )
            if axis_config.name != expected_name:
                raise ConfigurationError(
                    f"axis {axis} must map to {expected_name}, got {axis_config.name!r}"
                )
            if axis_config.positive_direction != expected_positive_direction:
                raise ConfigurationError(
                    f"axis {axis} positive direction must be {expected_positive_direction}, "
                    f"got {axis_config.positive_direction!r}"
                )
            if axis_config.rated_torque_nm is None or axis_config.rated_torque_nm <= 0:
                raise ConfigurationError(f"axes.{axis}.rated_torque_nm must be positive")
            if axis_config.counts_per_mm is None or axis_config.counts_per_mm <= 0:
                raise ConfigurationError(f"axes.{axis}.counts_per_mm must be positive")
            if (
                axis_config.command_counts_per_motor_revolution is None
                or axis_config.command_counts_per_motor_revolution <= 0
            ):
                raise ConfigurationError(
                    f"axes.{axis}.command_counts_per_motor_revolution must be positive"
                )
            if axis_config.units is None or axis_config.units <= 0:
                raise ConfigurationError(f"axes.{axis}.units must be positive")


def _optional_float(value: object) -> float | None:
    return None if value is None else float(value)


def _optional_string(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _required_bool(value: object, field: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigurationError(f"{field} must be true or false")
    return value
