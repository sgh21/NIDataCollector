from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import shutil
import threading
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping

from .config import AxisConfig
from .controller import ZMotionController
from .errors import ConfigurationError, SafetyError
from .models import AxisState, AxisType, ControllerInfo


SCHEMA_VERSION = 1
PHASE_STABLE = "stable"
PHASE_MOTION_IN_PROGRESS = "motion_in_progress"


@dataclass(frozen=True, slots=True)
class AxisCoordinate:
    axis: int
    name: str
    counts_per_mm: float
    command_position: float
    feedback_position: float
    drive_actual_position: int | None


@dataclass(frozen=True, slots=True)
class AxisCoordinateOffsetRepair:
    axis: int
    name: str
    counts_per_mm: float
    current_command_position: float
    current_feedback_position: float
    current_drive_actual_position: int
    saved_command_offset: float
    saved_feedback_offset: float
    target_command_position: float
    target_feedback_position: float
    command_adjustment: float
    feedback_adjustment: float
    requires_write: bool


@dataclass(frozen=True, slots=True)
class CoordinateCheckpoint:
    schema_version: int
    sequence: int
    saved_at_utc: str
    controller_model: str
    controller_id: str
    phase: str
    reason: str
    origin_defined: bool
    axes: tuple[AxisCoordinate, ...]

    @property
    def stable(self) -> bool:
        return self.phase == PHASE_STABLE

    def axis(self, axis: int) -> AxisCoordinate:
        for coordinate in self.axes:
            if coordinate.axis == int(axis):
                return coordinate
        raise KeyError(axis)


class CoordinateCheckpointStore:
    """Atomic PC-side journal for the last trustworthy controller coordinates."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.backup_path = self.path.with_suffix(self.path.suffix + ".bak")
        self.motion_marker_path = self.path.with_suffix(self.path.suffix + ".motion")
        self._lock = threading.RLock()
        self._current: CoordinateCheckpoint | None = None
        self._last_sequence = 0

    def load(self) -> CoordinateCheckpoint | None:
        with self._lock:
            primary_error: Exception | None = None
            if self.path.exists():
                try:
                    checkpoint = self._read(self.path)
                    checkpoint = self._apply_motion_marker(checkpoint)
                    self._remember(checkpoint)
                    return checkpoint
                except Exception as exc:
                    primary_error = exc
            if self.backup_path.exists():
                try:
                    checkpoint = self._read(self.backup_path)
                    checkpoint = self._apply_motion_marker(checkpoint)
                    self._remember(checkpoint)
                    return checkpoint
                except Exception as backup_error:
                    if primary_error is not None:
                        raise ConfigurationError(
                            f"Coordinate checkpoint and backup are invalid: "
                            f"{primary_error}; {backup_error}"
                        ) from backup_error
                    raise
            if primary_error is not None:
                raise ConfigurationError(
                    f"Coordinate checkpoint is invalid and no valid backup exists: {primary_error}"
                ) from primary_error
            self._current = None
            self._last_sequence = 0
            return None

    def save_stable(
        self,
        *,
        controller_info: ControllerInfo,
        states: Iterable[AxisState],
        axis_configs: Mapping[int, AxisConfig],
        drive_actual_positions: Mapping[int, int | None],
        origin_defined: bool,
        reason: str,
    ) -> CoordinateCheckpoint:
        state_values = tuple(states)
        _validate_coordinate_states(state_values)
        coordinates = []
        for state in sorted(state_values, key=lambda item: item.axis):
            config = axis_configs[state.axis]
            if config.counts_per_mm is None:
                raise ConfigurationError(
                    f"Axis {state.axis} has no counts_per_mm for coordinate persistence"
                )
            coordinates.append(
                AxisCoordinate(
                    axis=state.axis,
                    name=config.name,
                    counts_per_mm=float(config.counts_per_mm),
                    command_position=float(state.command_position),
                    feedback_position=float(state.feedback_position),
                    drive_actual_position=drive_actual_positions.get(state.axis),
                )
            )
        if not coordinates:
            raise ConfigurationError("Cannot save an empty coordinate checkpoint")
        checkpoint = CoordinateCheckpoint(
            schema_version=SCHEMA_VERSION,
            sequence=self._next_sequence(),
            saved_at_utc=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            controller_model=controller_info.model,
            controller_id=controller_info.controller_id,
            phase=PHASE_STABLE,
            reason=str(reason),
            origin_defined=bool(origin_defined),
            axes=tuple(coordinates),
        )
        self._write(checkpoint)
        try:
            self.motion_marker_path.unlink()
        except FileNotFoundError:
            pass
        return checkpoint

    def mark_motion_started(self, reason: str) -> CoordinateCheckpoint:
        with self._lock:
            current = self._current if self._current is not None else self.load()
            if current is None:
                raise SafetyError(
                    "No stable coordinate checkpoint exists; capture one before starting motion"
                )
            self.path.parent.mkdir(parents=True, exist_ok=True)
            marker = (
                json.dumps(
                    {
                        "started_at_utc": datetime.now(timezone.utc).isoformat(
                            timespec="milliseconds"
                        ),
                        "reason": str(reason),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
                + "\n"
            ).encode("utf-8")
            _write_fsynced(self.motion_marker_path, marker)
            checkpoint = replace(
                current,
                sequence=self._next_sequence(),
                saved_at_utc=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                phase=PHASE_MOTION_IN_PROGRESS,
                reason=str(reason),
            )
            self._write(checkpoint)
            return checkpoint

    def _apply_motion_marker(
        self, checkpoint: CoordinateCheckpoint
    ) -> CoordinateCheckpoint:
        if not self.motion_marker_path.exists() or not checkpoint.stable:
            return checkpoint
        return replace(
            checkpoint,
            phase=PHASE_MOTION_IN_PROGRESS,
            reason="persistent motion marker exists; stable restore is forbidden",
        )

    def _next_sequence(self) -> int:
        with self._lock:
            self._last_sequence += 1
            return self._last_sequence

    def _remember(self, checkpoint: CoordinateCheckpoint) -> None:
        self._current = checkpoint
        self._last_sequence = max(self._last_sequence, checkpoint.sequence)

    def _write(self, checkpoint: CoordinateCheckpoint) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = _checkpoint_payload(checkpoint)
            encoded_payload = _canonical_json(payload)
            document = {
                "payload": payload,
                "sha256": hashlib.sha256(encoded_payload).hexdigest(),
            }
            encoded_document = (
                json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
            temporary = self.path.with_suffix(self.path.suffix + ".tmp")
            backup_temporary = self.backup_path.with_suffix(
                self.backup_path.suffix + ".tmp"
            )
            try:
                _write_fsynced(temporary, encoded_document)
                if self.path.exists():
                    try:
                        self._read(self.path)
                    except Exception:
                        pass
                    else:
                        shutil.copyfile(self.path, backup_temporary)
                        _fsync_existing_file(backup_temporary)
                        os.replace(backup_temporary, self.backup_path)
                os.replace(temporary, self.path)
            finally:
                for residue in (temporary, backup_temporary):
                    try:
                        residue.unlink()
                    except FileNotFoundError:
                        pass
            self._remember(checkpoint)

    @staticmethod
    def _read(path: Path) -> CoordinateCheckpoint:
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
            payload = document["payload"]
            expected = str(document["sha256"])
        except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ConfigurationError(f"Cannot parse {path}: {exc}") from exc
        actual = hashlib.sha256(_canonical_json(payload)).hexdigest()
        if not _constant_time_equal(actual, expected):
            raise ConfigurationError(f"Checksum mismatch in {path}")
        return _checkpoint_from_payload(payload)


def capture_stable_coordinates(
    controller: ZMotionController,
    axes: Iterable[int],
    *,
    samples: int = 3,
    sample_interval_seconds: float = 0.05,
    tolerance_counts: float = 2.0,
) -> tuple[tuple[AxisState, ...], dict[int, int | None]]:
    """Capture disabled, alarm-free coordinates that remain stable across samples."""

    axis_list = tuple(int(axis) for axis in axes)
    if not axis_list:
        raise ConfigurationError("At least one axis is required for a coordinate checkpoint")
    if samples < 2:
        raise ConfigurationError("Stable coordinate capture requires at least two samples")
    if not 0.01 <= sample_interval_seconds <= 1.0:
        raise ConfigurationError("Coordinate sample interval must be in [0.01, 1.0]")
    if not math.isfinite(tolerance_counts) or tolerance_counts < 0:
        raise ConfigurationError("Coordinate stability tolerance must be non-negative and finite")
    if controller.master_enabled():
        raise SafetyError("Cannot checkpoint coordinates while WDOG is enabled")

    history: list[tuple[AxisState, ...]] = []
    for sample_index in range(samples):
        states = tuple(controller.read_axes(axis_list))
        _validate_coordinate_states(states)
        history.append(states)
        if sample_index + 1 < samples:
            time.sleep(sample_interval_seconds)
    if controller.master_enabled():
        raise SafetyError("WDOG changed while capturing coordinates")

    for axis in axis_list:
        command_values = [
            next(state.command_position for state in states if state.axis == axis)
            for states in history
        ]
        feedback_values = [
            next(state.feedback_position for state in states if state.axis == axis)
            for states in history
        ]
        if max(command_values) - min(command_values) > tolerance_counts:
            raise SafetyError(f"Axis {axis} DPOS is not stable enough for persistence")
        if max(feedback_values) - min(feedback_values) > tolerance_counts:
            raise SafetyError(f"Axis {axis} MPOS is not stable enough for persistence")

    drives = controller.read_drive_nodes(axis_list)
    drive_positions: dict[int, int | None] = {}
    for drive in drives:
        errors = list(drive.read_errors)
        if (
            not drive.bus_node.exists
            or drive.bus_node.communication_error
            or drive.bus_node.node_error
            or drive.bus_node.read_error
        ):
            errors.append("EtherCAT node is not healthy")
        if drive.standard_error_code not in (None, 0):
            errors.append(f"0x603F=0x{drive.standard_error_code:04X}")
        if drive.manufacturer_fault_code not in (None, 0):
            errors.append(f"0x203F=0x{drive.manufacturer_fault_code:08X}")
        if drive.mode_display != 8:
            errors.append(f"mode display is {drive.mode_display!r}, expected CSP 8")
        if errors:
            raise SafetyError(
                f"Drive node {drive.node} is not alarm-free: " + "; ".join(errors)
            )
        drive_positions[drive.node] = drive.actual_position
    return history[-1], drive_positions


def checkpoint_compatibility_errors(
    checkpoint: CoordinateCheckpoint,
    controller_info: ControllerInfo,
    axis_configs: Mapping[int, AxisConfig],
) -> tuple[str, ...]:
    errors: list[str] = []
    if checkpoint.schema_version != SCHEMA_VERSION:
        errors.append(
            f"schema {checkpoint.schema_version} != supported {SCHEMA_VERSION}"
        )
    if checkpoint.controller_model != controller_info.model:
        errors.append(
            f"controller model {checkpoint.controller_model!r} != {controller_info.model!r}"
        )
    if checkpoint.controller_id != controller_info.controller_id:
        errors.append(
            f"controller ID {checkpoint.controller_id!r} != {controller_info.controller_id!r}"
        )
    saved_axes = {coordinate.axis: coordinate for coordinate in checkpoint.axes}
    if set(saved_axes) != set(axis_configs):
        errors.append(
            f"saved axes {sorted(saved_axes)} != configured axes {sorted(axis_configs)}"
        )
    for axis, config in axis_configs.items():
        coordinate = saved_axes.get(axis)
        if coordinate is None:
            continue
        if coordinate.name != config.name:
            errors.append(
                f"axis {axis} name {coordinate.name!r} != configured {config.name!r}"
            )
        if config.counts_per_mm is None or not math.isclose(
            coordinate.counts_per_mm,
            config.counts_per_mm,
            rel_tol=0.0,
            abs_tol=1e-9,
        ):
            errors.append(
                f"axis {axis} counts_per_mm {coordinate.counts_per_mm:g} "
                f"!= configured {config.counts_per_mm!r}"
            )
    return tuple(errors)


def checkpoint_matches_states(
    checkpoint: CoordinateCheckpoint,
    states: Iterable[AxisState],
    *,
    tolerance_counts: float = 2.0,
) -> bool:
    by_axis = {state.axis: state for state in states}
    if set(by_axis) != {coordinate.axis for coordinate in checkpoint.axes}:
        return False
    return all(
        abs(by_axis[coordinate.axis].command_position - coordinate.command_position)
        <= tolerance_counts
        and abs(by_axis[coordinate.axis].feedback_position - coordinate.feedback_position)
        <= tolerance_counts
        for coordinate in checkpoint.axes
    )


def coordinate_offset_continuity_errors(
    checkpoint: CoordinateCheckpoint,
    states: Iterable[AxisState],
    drive_actual_positions: Mapping[int, int | None],
    *,
    tolerance_counts: float = 2.0,
) -> tuple[str, ...]:
    """Check that controller coordinates kept the same offset from drive position."""

    if not math.isfinite(tolerance_counts) or tolerance_counts < 0:
        raise ConfigurationError(
            "Coordinate continuity tolerance must be non-negative and finite"
        )
    errors: list[str] = []
    current_by_axis = {state.axis: state for state in states}
    saved_by_axis = {coordinate.axis: coordinate for coordinate in checkpoint.axes}
    if set(current_by_axis) != set(saved_by_axis):
        errors.append(
            f"current axes {sorted(current_by_axis)} != saved axes "
            f"{sorted(saved_by_axis)}"
        )
        return tuple(errors)

    for axis in sorted(saved_by_axis):
        saved = saved_by_axis[axis]
        current = current_by_axis[axis]
        current_drive = drive_actual_positions.get(axis)
        if saved.drive_actual_position is None:
            errors.append(f"axis {axis} saved drive actual position is unavailable")
            continue
        if current_drive is None:
            errors.append(f"axis {axis} current drive actual position is unavailable")
            continue
        saved_dpos_offset = (
            saved.command_position - saved.drive_actual_position
        )
        current_dpos_offset = current.command_position - current_drive
        saved_mpos_offset = (
            saved.feedback_position - saved.drive_actual_position
        )
        current_mpos_offset = current.feedback_position - current_drive
        if abs(current_dpos_offset - saved_dpos_offset) > tolerance_counts:
            errors.append(
                f"axis {axis} DPOS/drive offset changed by "
                f"{current_dpos_offset - saved_dpos_offset:+g} counts"
            )
        if abs(current_mpos_offset - saved_mpos_offset) > tolerance_counts:
            errors.append(
                f"axis {axis} MPOS/drive offset changed by "
                f"{current_mpos_offset - saved_mpos_offset:+g} counts"
            )
    return tuple(errors)


def interrupted_motion_continuity_errors(
    checkpoint: CoordinateCheckpoint,
    states: Iterable[AxisState],
    drive_actual_positions: Mapping[int, int | None],
    *,
    tolerance_counts: float = 2.0,
) -> tuple[str, ...]:
    errors: list[str] = []
    if checkpoint.phase != PHASE_MOTION_IN_PROGRESS:
        errors.append(
            f"checkpoint phase is {checkpoint.phase!r}, expected "
            f"{PHASE_MOTION_IN_PROGRESS!r}"
        )
    errors.extend(
        coordinate_offset_continuity_errors(
            checkpoint,
            states,
            drive_actual_positions,
            tolerance_counts=tolerance_counts,
        )
    )
    return tuple(errors)


def build_coordinate_offset_repair_plan(
    checkpoint: CoordinateCheckpoint,
    states: Iterable[AxisState],
    drive_actual_positions: Mapping[int, int | None],
    *,
    tolerance_counts: float = 2.0,
) -> tuple[AxisCoordinateOffsetRepair, ...]:
    """Reapply saved work-coordinate offsets at each drive's current position."""

    if checkpoint.phase != PHASE_MOTION_IN_PROGRESS:
        raise SafetyError(
            "Coordinate-offset repair requires a motion_in_progress checkpoint"
        )
    if not checkpoint.origin_defined:
        raise SafetyError(
            "Coordinate-offset repair requires a previously defined work origin"
        )
    if not math.isfinite(tolerance_counts) or tolerance_counts < 0:
        raise ConfigurationError(
            "Coordinate repair tolerance must be non-negative and finite"
        )
    current_by_axis = {state.axis: state for state in states}
    saved_by_axis = {coordinate.axis: coordinate for coordinate in checkpoint.axes}
    if set(current_by_axis) != set(saved_by_axis):
        raise SafetyError(
            f"Current axes {sorted(current_by_axis)} do not match saved axes "
            f"{sorted(saved_by_axis)}"
        )

    repairs: list[AxisCoordinateOffsetRepair] = []
    for axis in sorted(saved_by_axis):
        saved = saved_by_axis[axis]
        current = current_by_axis[axis]
        current_drive = drive_actual_positions.get(axis)
        if saved.drive_actual_position is None:
            raise SafetyError(
                f"Axis {axis} saved drive actual position is unavailable"
            )
        if current_drive is None:
            raise SafetyError(
                f"Axis {axis} current drive actual position is unavailable"
            )
        saved_command_offset = (
            saved.command_position - saved.drive_actual_position
        )
        saved_feedback_offset = (
            saved.feedback_position - saved.drive_actual_position
        )
        target_command = current_drive + saved_command_offset
        target_feedback = current_drive + saved_feedback_offset
        command_adjustment = target_command - current.command_position
        feedback_adjustment = target_feedback - current.feedback_position
        repairs.append(
            AxisCoordinateOffsetRepair(
                axis=axis,
                name=saved.name,
                counts_per_mm=saved.counts_per_mm,
                current_command_position=current.command_position,
                current_feedback_position=current.feedback_position,
                current_drive_actual_position=current_drive,
                saved_command_offset=saved_command_offset,
                saved_feedback_offset=saved_feedback_offset,
                target_command_position=target_command,
                target_feedback_position=target_feedback,
                command_adjustment=command_adjustment,
                feedback_adjustment=feedback_adjustment,
                requires_write=(
                    abs(command_adjustment) > tolerance_counts
                    or abs(feedback_adjustment) > tolerance_counts
                ),
            )
        )
    return tuple(repairs)


def _validate_coordinate_states(states: Iterable[AxisState]) -> None:
    for state in states:
        if not math.isfinite(state.command_position) or not math.isfinite(
            state.feedback_position
        ):
            raise SafetyError(
                f"Axis {state.axis} DPOS/MPOS must be finite for coordinate persistence"
            )
        if state.enabled:
            raise SafetyError(f"Axis {state.axis} must be disabled for coordinate persistence")
        if not state.idle:
            raise SafetyError(f"Axis {state.axis} must be idle for coordinate persistence")
        if state.status_word != 0:
            raise SafetyError(
                f"Axis {state.axis} AXISSTATUS must be zero, got 0x{state.status_word:X}"
            )
        if state.axis_type != int(AxisType.ETHERCAT_CSP):
            raise SafetyError(
                f"Axis {state.axis} must be in CSP mode, got ATYPE={state.axis_type}"
            )
        if state.axis_address != state.axis + 1 or state.drive_profile < 30:
            raise SafetyError(
                f"Axis {state.axis} mapping/profile is invalid for coordinate persistence"
            )


def _checkpoint_payload(checkpoint: CoordinateCheckpoint) -> dict[str, object]:
    payload = asdict(checkpoint)
    payload["axes"] = [asdict(axis) for axis in checkpoint.axes]
    return payload


def _checkpoint_from_payload(payload: object) -> CoordinateCheckpoint:
    if not isinstance(payload, dict):
        raise ConfigurationError("Coordinate checkpoint payload must be an object")
    try:
        axes_value = payload["axes"]
        if not isinstance(axes_value, list):
            raise TypeError("axes must be a list")
        axes = tuple(
            AxisCoordinate(
                axis=int(value["axis"]),
                name=str(value["name"]),
                counts_per_mm=float(value["counts_per_mm"]),
                command_position=float(value["command_position"]),
                feedback_position=float(value["feedback_position"]),
                drive_actual_position=(
                    None
                    if value.get("drive_actual_position") is None
                    else int(value["drive_actual_position"])
                ),
            )
            for value in axes_value
        )
        checkpoint = CoordinateCheckpoint(
            schema_version=int(payload["schema_version"]),
            sequence=int(payload["sequence"]),
            saved_at_utc=str(payload["saved_at_utc"]),
            controller_model=str(payload["controller_model"]),
            controller_id=str(payload["controller_id"]),
            phase=str(payload["phase"]),
            reason=str(payload["reason"]),
            origin_defined=bool(payload["origin_defined"]),
            axes=axes,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ConfigurationError(f"Invalid coordinate checkpoint payload: {exc}") from exc
    if checkpoint.schema_version != SCHEMA_VERSION:
        raise ConfigurationError(
            f"Unsupported coordinate checkpoint schema {checkpoint.schema_version}"
        )
    if checkpoint.sequence < 1:
        raise ConfigurationError("Coordinate checkpoint sequence must be positive")
    if checkpoint.phase not in (PHASE_STABLE, PHASE_MOTION_IN_PROGRESS):
        raise ConfigurationError(f"Unknown coordinate checkpoint phase {checkpoint.phase!r}")
    if not checkpoint.axes or len({axis.axis for axis in checkpoint.axes}) != len(
        checkpoint.axes
    ):
        raise ConfigurationError("Coordinate checkpoint axes must be non-empty and unique")
    for axis in checkpoint.axes:
        values = (
            axis.counts_per_mm,
            axis.command_position,
            axis.feedback_position,
        )
        if not all(math.isfinite(value) for value in values) or axis.counts_per_mm <= 0:
            raise ConfigurationError("Coordinate checkpoint contains invalid numeric values")
    return checkpoint


def _canonical_json(payload: object) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _write_fsynced(path: Path, data: bytes) -> None:
    with path.open("wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _fsync_existing_file(path: Path) -> None:
    # Windows rejects fsync on a read-only descriptor. r+b does not modify the
    # file by itself but provides a flushable handle on every supported host.
    with path.open("r+b") as stream:
        os.fsync(stream.fileno())


def _constant_time_equal(left: str, right: str) -> bool:
    return hmac.compare_digest(left, right)
