from __future__ import annotations

import math

from .errors import ConfigurationError


# The SV630N V16 ESI declares 0x607F=0x06400000 at the 6000 rpm
# drive-speed ceiling. This is 2^20 velocity units per motor revolution.
SV630N_VELOCITY_UNITS_PER_MOTOR_REVOLUTION = 1 << 20


def counts_to_mm(counts: float, counts_per_mm: float) -> float:
    return float(counts) / _positive_finite("counts_per_mm", counts_per_mm)


def mm_to_counts(millimetres: float, counts_per_mm: float) -> float:
    return float(millimetres) * _positive_finite("counts_per_mm", counts_per_mm)


def torque_per_mille_to_percent(per_mille: float) -> float:
    return float(per_mille) / 10.0


def torque_percent_to_per_mille(percent: float) -> int:
    return round(float(percent) * 10.0)


def torque_per_mille_to_nm(per_mille: float, rated_torque_nm: float) -> float:
    return float(per_mille) / 1000.0 * _positive_finite("rated_torque_nm", rated_torque_nm)


def torque_nm_to_per_mille(torque_nm: float, rated_torque_nm: float) -> int:
    return round(float(torque_nm) / _positive_finite("rated_torque_nm", rated_torque_nm) * 1000.0)


def motor_rpm_from_command_speed(
    command_counts_per_second: float,
    command_counts_per_motor_revolution: float,
) -> float:
    """Convert controller command counts/s to motor rpm using the confirmed gear scale."""

    speed = _positive_finite("command_counts_per_second", command_counts_per_second)
    counts_per_revolution = _positive_finite(
        "command_counts_per_motor_revolution", command_counts_per_motor_revolution
    )
    return speed / counts_per_revolution * 60.0


def sv630n_profile_velocity_raw_from_command_speed(
    command_counts_per_second: float,
    command_counts_per_motor_revolution: float,
) -> int:
    """Convert controller command counts/s to the SV630N 0x607F raw velocity scale."""

    speed = _positive_finite("command_counts_per_second", command_counts_per_second)
    counts_per_revolution = _positive_finite(
        "command_counts_per_motor_revolution", command_counts_per_motor_revolution
    )
    return max(
        1,
        round(
            speed
            / counts_per_revolution
            * SV630N_VELOCITY_UNITS_PER_MOTOR_REVOLUTION
        ),
    )


def _positive_finite(name: str, value: float) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ConfigurationError(f"{name} must be a positive finite number")
    return number
