from __future__ import annotations

import math
from collections.abc import Iterable

from .conversion import counts_to_mm, mm_to_counts
from .errors import ConfigurationError


LINEAR_UNITS = ("mm", "counts")
TORQUE_UNITS = ("%", "N·m")


def convert_linear_text(
    text: str,
    from_unit: str,
    to_unit: str,
    counts_per_mm: float,
) -> str:
    """Convert one editable UI field without silently reinterpreting its value."""

    stripped = text.strip()
    if not stripped:
        return ""
    _require_unit(from_unit, LINEAR_UNITS, "linear")
    _require_unit(to_unit, LINEAR_UNITS, "linear")
    value = _finite_float(stripped, "linear field")
    if from_unit == to_unit:
        return _format_number(value)
    converted = (
        mm_to_counts(value, counts_per_mm)
        if from_unit == "mm"
        else counts_to_mm(value, counts_per_mm)
    )
    return _format_number(converted)


def convert_linear_texts(
    texts: Iterable[str],
    from_unit: str,
    to_unit: str,
    counts_per_mm: float,
) -> tuple[str, ...]:
    """Convert a group atomically; an invalid field raises before the caller mutates UI state."""

    return tuple(
        convert_linear_text(text, from_unit, to_unit, counts_per_mm) for text in texts
    )


def convert_torque_text(
    text: str,
    from_unit: str,
    to_unit: str,
    rated_torque_nm: float,
) -> str:
    stripped = text.strip()
    if not stripped:
        return ""
    _require_unit(from_unit, TORQUE_UNITS, "torque")
    _require_unit(to_unit, TORQUE_UNITS, "torque")
    rating = _positive_finite(rated_torque_nm, "rated torque")
    value = _finite_float(stripped, "torque field")
    if from_unit == to_unit:
        return _format_number(value)
    converted = value / 100.0 * rating if from_unit == "%" else value / rating * 100.0
    return _format_number(converted)


def _finite_float(text: str, name: str) -> float:
    try:
        value = float(text)
    except ValueError as exc:
        raise ValueError(f"{name} is not a number: {text!r}") from exc
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite")
    return value


def _positive_finite(value: float, name: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ConfigurationError(f"{name} must be a positive finite number")
    return number


def _require_unit(value: str, allowed: tuple[str, ...], kind: str) -> None:
    if value not in allowed:
        raise ValueError(f"Unsupported {kind} unit: {value!r}")


def _format_number(value: float) -> str:
    if math.isclose(value, 0.0, rel_tol=0.0, abs_tol=5e-13):
        value = 0.0
    return format(value, ".12g")
