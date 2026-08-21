from __future__ import annotations

import math
import threading
import time
from pathlib import Path
from types import TracebackType
from typing import Iterable

from .errors import ConfigurationError, NotConnectedError, SafetyError, ZMotionApiError
from .models import (
    AxisKinematics,
    AxisMotionParameters,
    AxisState,
    AxisType,
    BusNodeState,
    BusState,
    ControllerInfo,
    DriveNodeState,
    SdoType,
    SystemSpecification,
    TorqueAxisConfiguration,
    TorqueReading,
)
from .native import Handle, NativeLibrary


class ZMotionController:
    """Thread-safe, typed interface to one ECI controller connection."""

    def __init__(self, dll_directory: Path | None = None) -> None:
        self._dll_directory = dll_directory
        self._native: NativeLibrary | None = None
        self._handle: Handle | None = None
        self._lock = threading.RLock()
        self.ip_address: str | None = None

    @property
    def connected(self) -> bool:
        return self._handle is not None and bool(self._handle.value)

    def connect(self, ip_address: str) -> ControllerInfo:
        with self._lock:
            if self.connected:
                self.disconnect()
            if self._native is None:
                self._native = NativeLibrary(self._dll_directory)
            self._handle = self._native.open_eth(ip_address)
            self.ip_address = ip_address
            return self._native.get_controller_info(self._handle)

    def disconnect(self) -> None:
        with self._lock:
            if self._handle is not None and self._handle.value and self._native is not None:
                self._native.close(self._handle)
            self._handle = None
            self.ip_address = None

    def close(self) -> None:
        with self._lock:
            self.disconnect()
            if self._native is not None:
                self._native.close_library()
                self._native = None

    def __enter__(self) -> "ZMotionController":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def controller_info(self) -> ControllerInfo:
        with self._lock:
            native, handle = self._connection()
            return native.get_controller_info(handle)

    def system_specification(self) -> SystemSpecification:
        with self._lock:
            native, handle = self._connection()
            return native.get_system_specification(handle)

    def read_bus_state(self, slot: int = 0, expected_nodes: int | None = None) -> BusState:
        if slot < 0:
            raise ConfigurationError("Bus slot must be non-negative")
        if expected_nodes is not None and expected_nodes < 0:
            raise ConfigurationError("Expected node count must be non-negative")
        with self._lock:
            native, handle = self._connection()
            initialized: bool | None = None
            initialization_error: str | None = None
            node_count: int | None = None
            node_count_error: str | None = None
            try:
                initialized = native.get_bus_init_status(handle)
            except ZMotionApiError as exc:
                initialization_error = str(exc)
            try:
                node_count = native.get_node_count(handle, slot)
            except ZMotionApiError as exc:
                node_count_error = str(exc)
            nodes: list[BusNodeState] = []
            nodes_to_read = max(node_count or 0, expected_nodes or 0)
            for node in range(nodes_to_read):
                try:
                    nodes.append(self._read_bus_node(native, handle, slot, node))
                except ZMotionApiError as exc:
                    nodes.append(
                        BusNodeState(
                            slot=slot,
                            node=node,
                            raw_status=0,
                            exists=False,
                            communication_error=False,
                            node_error=False,
                            read_error=str(exc),
                        )
                    )
            return BusState(
                slot=slot,
                initialized=initialized,
                node_count=node_count,
                nodes=tuple(nodes),
                initialization_error=initialization_error,
                node_count_error=node_count_error,
            )

    def read_bus_node(self, node: int, slot: int = 0) -> BusNodeState:
        if slot < 0 or node < 0:
            raise ConfigurationError("Bus slot and node must be non-negative")
        with self._lock:
            native, handle = self._connection()
            return self._read_bus_node(native, handle, slot, node)

    def stop_bus(self, slot: int = 0) -> str:
        if slot < 0:
            raise ConfigurationError("Bus slot must be non-negative")
        with self._lock:
            native, handle = self._connection()
            return native.stop_bus(handle, slot)

    def scan_bus(self, slot: int = 0) -> str:
        if slot < 0:
            raise ConfigurationError("Bus slot must be non-negative")
        with self._lock:
            native, handle = self._connection()
            return native.scan_bus(handle, slot)

    def start_bus(self, slot: int = 0) -> str:
        if slot < 0:
            raise ConfigurationError("Bus slot must be non-negative")
        with self._lock:
            native, handle = self._connection()
            return native.start_bus(handle, slot)

    def read_drive_node(self, node: int, slot: int = 0) -> DriveNodeState:
        """Read standard SV630N/CiA 402 objects directly from one bus node."""
        if slot < 0 or node < 0:
            raise ConfigurationError("Bus slot and node must be non-negative")
        with self._lock:
            native, handle = self._connection()
            try:
                bus_node = self._read_bus_node(native, handle, slot, node)
            except ZMotionApiError as exc:
                bus_node = BusNodeState(
                    slot=slot,
                    node=node,
                    raw_status=0,
                    exists=False,
                    communication_error=False,
                    node_error=False,
                    read_error=str(exc),
                )

            if not bus_node.exists:
                reason = bus_node.read_error or "node is not present in the controller scan result"
                return DriveNodeState(
                    slot=slot,
                    node=node,
                    bus_node=bus_node,
                    read_errors=(reason,),
                )

            values: dict[str, int | None] = {}
            errors: list[str] = []
            objects = (
                ("status_word", 0x6041, 0, SdoType.UINT16),
                ("standard_error_code", 0x603F, 0, SdoType.UINT16),
                ("mode_display", 0x6061, 0, SdoType.INT8),
                ("manufacturer_fault_code", 0x203F, 0, SdoType.UINT32),
                ("digital_input_electrical_status", 0x200B, 4, SdoType.UINT16),
                ("actual_position", 0x6064, 0, SdoType.INT32),
                ("actual_velocity", 0x606C, 0, SdoType.INT32),
                ("actual_torque_per_mille", 0x6077, 0, SdoType.INT16),
            )
            for name, index, subindex, data_type in objects:
                try:
                    values[name] = native.read_sdo_node(
                        handle,
                        slot,
                        node,
                        index,
                        subindex,
                        int(data_type),
                    )
                except ZMotionApiError as exc:
                    values[name] = None
                    errors.append(f"0x{index:04X}:{subindex:02X} {exc}")
            return DriveNodeState(
                slot=slot,
                node=node,
                bus_node=bus_node,
                status_word=values["status_word"],
                standard_error_code=values["standard_error_code"],
                mode_display=values["mode_display"],
                manufacturer_fault_code=values["manufacturer_fault_code"],
                digital_input_electrical_status=values["digital_input_electrical_status"],
                actual_position=values["actual_position"],
                actual_velocity=values["actual_velocity"],
                actual_torque_per_mille=values["actual_torque_per_mille"],
                read_errors=tuple(errors),
            )

    def read_drive_nodes(self, nodes: Iterable[int], slot: int = 0) -> list[DriveNodeState]:
        return [self.read_drive_node(node, slot) for node in nodes]

    def read_axis(self, axis: int, rated_torque_nm: float | None = None) -> AxisState:
        axis = self._axis(axis)
        with self._lock:
            native, handle = self._connection()
            axis_type = native.get_int("ZAux_Direct_GetAtype", handle, axis)
            drive_profile = round(native.get_parameter(handle, "DRIVE_PROFILE", axis))
            torque: TorqueReading | None = None
            torque_error: str | None = None
            torque_configuration_error = _torque_configuration_error(axis_type, drive_profile)
            if torque_configuration_error is not None:
                torque_error = torque_configuration_error
            else:
                try:
                    raw_torque = native.get_int("ZAux_BusCmd_GetDriveTorque", handle, axis)
                    torque = TorqueReading(
                        per_mille=raw_torque,
                        percent=raw_torque / 10.0,
                        newton_metre=(
                            None if rated_torque_nm is None else raw_torque / 1000.0 * rated_torque_nm
                        ),
                    )
                except ZMotionApiError as exc:
                    torque_error = str(exc)

            return AxisState(
                axis=axis,
                axis_type=axis_type,
                axis_address=native.get_int("ZAux_Direct_GetAxisAddress", handle, axis),
                enabled=bool(native.get_int("ZAux_Direct_GetAxisEnable", handle, axis)),
                idle=bool(native.get_int("ZAux_Direct_GetIfIdle", handle, axis)),
                command_position=native.get_float("ZAux_Direct_GetDpos", handle, axis),
                feedback_position=native.get_float("ZAux_Direct_GetMpos", handle, axis),
                feedback_speed=native.get_float("ZAux_Direct_GetMspeed", handle, axis),
                status_word=native.get_int("ZAux_Direct_GetAxisStatus", handle, axis),
                drive_profile=drive_profile,
                torque=torque,
                torque_error=torque_error,
            )

    def read_axes(
        self,
        axes: Iterable[int],
        rated_torque_nm: dict[int, float | None] | None = None,
    ) -> list[AxisState]:
        ratings = rated_torque_nm or {}
        return [self.read_axis(axis, ratings.get(axis)) for axis in axes]

    def read_axis_kinematics(self, axes: Iterable[int]) -> dict[int, AxisKinematics]:
        """Read only MPOS/MSPEED for several axes under one controller lock."""
        normalized_axes = tuple(self._axis(axis) for axis in axes)
        with self._lock:
            native, handle = self._connection()
            return {
                axis: AxisKinematics(
                    axis=axis,
                    feedback_position=native.get_float(
                        "ZAux_Direct_GetMpos", handle, axis
                    ),
                    feedback_speed=native.get_float(
                        "ZAux_Direct_GetMspeed", handle, axis
                    ),
                )
                for axis in normalized_axes
            }

    def set_axes_coordinates(
        self,
        coordinates: dict[int, tuple[float, float]],
        *,
        verify_tolerance_counts: float = 2.0,
    ) -> None:
        """Set DPOS/MPOS offsets without movement while all target axes are safely idle.

        ``coordinates`` maps each axis to ``(dpos, mpos)``. The operation snapshots
        every target axis and attempts rollback if any write or readback fails.
        """

        if not coordinates:
            raise ConfigurationError("At least one axis coordinate is required")
        normalized: dict[int, tuple[float, float]] = {}
        for raw_axis, raw_values in coordinates.items():
            axis = self._axis(raw_axis)
            if axis in normalized:
                raise ConfigurationError(f"Axis {axis} is specified more than once")
            try:
                dpos, mpos = (float(raw_values[0]), float(raw_values[1]))
            except (IndexError, TypeError, ValueError) as exc:
                raise ConfigurationError(
                    f"Axis {axis} coordinate must contain finite DPOS and MPOS values"
                ) from exc
            if not math.isfinite(dpos) or not math.isfinite(mpos):
                raise ConfigurationError(
                    f"Axis {axis} coordinate must contain finite DPOS and MPOS values"
                )
            normalized[axis] = (dpos, mpos)
        tolerance = float(verify_tolerance_counts)
        if not math.isfinite(tolerance) or tolerance < 0:
            raise ConfigurationError(
                "Coordinate readback tolerance must be non-negative and finite"
            )

        with self._lock:
            native, handle = self._connection()
            if bool(round(native.get_parameter(handle, "WDOG", 0))):
                raise SafetyError("Cannot change coordinates while WDOG is enabled")
            original: dict[int, tuple[float, float]] = {}
            for axis in sorted(normalized):
                self._require_disabled(native, handle, axis)
                if not native.get_int("ZAux_Direct_GetIfIdle", handle, axis):
                    raise SafetyError(f"Axis {axis} must be idle before changing coordinates")
                axis_status = native.get_int("ZAux_Direct_GetAxisStatus", handle, axis)
                if axis_status:
                    raise SafetyError(
                        f"Axis {axis} AXISSTATUS must be zero before changing coordinates; "
                        f"got 0x{axis_status:X}"
                    )
                axis_type = native.get_int("ZAux_Direct_GetAtype", handle, axis)
                if axis_type != int(AxisType.ETHERCAT_CSP):
                    raise SafetyError(
                        f"Axis {axis} must be in CSP mode before changing coordinates; "
                        f"got ATYPE={axis_type}"
                    )
                original[axis] = (
                    native.get_float("ZAux_Direct_GetDpos", handle, axis),
                    native.get_float("ZAux_Direct_GetMpos", handle, axis),
                )

            def write_and_verify(
                axis: int,
                expected_dpos: float,
                expected_mpos: float,
            ) -> None:
                attempts: list[str] = []
                write_orders = (
                    (
                        "DPOS->MPOS",
                        (
                            ("ZAux_Direct_SetDpos", expected_dpos),
                            ("ZAux_Direct_SetMpos", expected_mpos),
                        ),
                    ),
                    (
                        "MPOS->DPOS",
                        (
                            ("ZAux_Direct_SetMpos", expected_mpos),
                            ("ZAux_Direct_SetDpos", expected_dpos),
                        ),
                    ),
                )
                for label, writes in write_orders:
                    for name, value in writes:
                        native.set_float(name, handle, axis, value)
                        # Old ECI3428 firmware may update the paired CSP coordinate
                        # on the next controller cycle. Let each half of the pair
                        # settle so a delayed MPOS update cannot overwrite the DPOS
                        # that intentionally follows it on the compatibility retry.
                        time.sleep(0.02)
                    actual_dpos = native.get_float(
                        "ZAux_Direct_GetDpos", handle, axis
                    )
                    actual_mpos = native.get_float(
                        "ZAux_Direct_GetMpos", handle, axis
                    )
                    attempts.append(
                        f"{label}: DPOS {actual_dpos:g}/{expected_dpos:g}, "
                        f"MPOS {actual_mpos:g}/{expected_mpos:g}"
                    )
                    if (
                        abs(actual_dpos - expected_dpos) <= tolerance
                        and abs(actual_mpos - expected_mpos) <= tolerance
                    ):
                        return
                raise SafetyError(
                    f"Axis {axis} coordinate readback mismatch after bounded retries; "
                    + "; ".join(attempts)
                )

            try:
                for axis, (dpos, mpos) in sorted(normalized.items()):
                    write_and_verify(axis, dpos, mpos)
            except BaseException as exc:
                rollback_errors: list[str] = []
                for axis, (dpos, mpos) in sorted(original.items()):
                    try:
                        write_and_verify(axis, dpos, mpos)
                    except BaseException as rollback_exc:
                        rollback_errors.append(
                            f"axis {axis}: {type(rollback_exc).__name__}: {rollback_exc}"
                        )
                detail = (
                    ""
                    if not rollback_errors
                    else "; rollback failed: " + "; ".join(rollback_errors)
                )
                raise SafetyError(
                    f"Coordinate update failed: {type(exc).__name__}: {exc}{detail}"
                ) from exc

    def master_enabled(self) -> bool:
        """Return the controller-wide WDOG/master-enable state."""
        with self._lock:
            native, handle = self._connection()
            return bool(round(native.get_parameter(handle, "WDOG", 0)))

    def set_master_enabled(self, enabled: bool) -> None:
        """Set WDOG. Callers must still enable individual axes explicitly."""
        with self._lock:
            native, handle = self._connection()
            native.set_parameter(handle, "WDOG", 0, float(bool(enabled)))

    def configure_ethercat_axis(
        self,
        axis: int,
        *,
        axis_address: int,
        axis_type: int,
        drive_profile: int,
    ) -> None:
        """Configure only runtime bus mapping while preserving scaling and motion parameters."""
        axis = self._axis(axis)
        if axis_address <= 0:
            raise ConfigurationError("EtherCAT axis address must be positive")
        if axis_type not in (65, 66, 67):
            raise ConfigurationError("EtherCAT axis type must be 65, 66, or 67")
        if drive_profile < 0:
            raise ConfigurationError("DRIVE_PROFILE must be non-negative")
        with self._lock:
            native, handle = self._connection()
            self._require_disabled(native, handle, axis)
            native.set_int("ZAux_Direct_SetAxisAddress", handle, axis, axis_address)
            native.set_int("ZAux_Direct_SetAtype", handle, axis, axis_type)
            native.set_parameter(handle, "DRIVE_PROFILE", axis, float(drive_profile))

    def read_axis_motion_parameters(self, axis: int) -> AxisMotionParameters:
        axis = self._axis(axis)
        with self._lock:
            native, handle = self._connection()
            return AxisMotionParameters(
                units=native.get_float("ZAux_Direct_GetUnits", handle, axis),
                speed=native.get_float("ZAux_Direct_GetSpeed", handle, axis),
                acceleration=native.get_float("ZAux_Direct_GetAccel", handle, axis),
                deceleration=native.get_float("ZAux_Direct_GetDecel", handle, axis),
            )

    def set_axis_motion_parameters(
        self,
        axis: int,
        parameters: AxisMotionParameters,
    ) -> None:
        """Set runtime scaling and ramps while the axis is disabled."""
        axis = self._axis(axis)
        _positive("units", parameters.units)
        _positive("speed", parameters.speed)
        _non_negative("acceleration", parameters.acceleration)
        _non_negative("deceleration", parameters.deceleration)
        with self._lock:
            native, handle = self._connection()
            self._require_disabled(native, handle, axis)
            native.set_float("ZAux_Direct_SetUnits", handle, axis, parameters.units)
            native.set_float("ZAux_Direct_SetSpeed", handle, axis, parameters.speed)
            native.set_float("ZAux_Direct_SetAccel", handle, axis, parameters.acceleration)
            native.set_float("ZAux_Direct_SetDecel", handle, axis, parameters.deceleration)

    def configure_position_axis(
        self,
        axis: int,
        *,
        units: float,
        speed: float,
        acceleration: float,
        deceleration: float,
        axis_address: int | None = None,
        drive_profile: int | None = None,
        fast_deceleration: float | None = None,
    ) -> None:
        axis = self._axis(axis)
        _positive("units", units)
        _positive("speed", speed)
        _positive("acceleration", acceleration)
        _positive("deceleration", deceleration)
        if fast_deceleration is not None:
            _positive("fast_deceleration", fast_deceleration)

        with self._lock:
            native, handle = self._connection()
            self._require_disabled(native, handle, axis)
            if axis_address is not None:
                native.set_int("ZAux_Direct_SetAxisAddress", handle, axis, int(axis_address))
            if drive_profile is not None:
                native.set_parameter(handle, "DRIVE_PROFILE", axis, float(drive_profile))
            native.set_int("ZAux_Direct_SetAtype", handle, axis, int(AxisType.ETHERCAT_CSP))
            native.set_float("ZAux_Direct_SetUnits", handle, axis, units)
            native.set_float("ZAux_Direct_SetSpeed", handle, axis, speed)
            native.set_float("ZAux_Direct_SetAccel", handle, axis, acceleration)
            native.set_float("ZAux_Direct_SetDecel", handle, axis, deceleration)
            if fast_deceleration is not None:
                native.set_float("ZAux_Direct_SetFastDec", handle, axis, fast_deceleration)

    def move_absolute(
        self,
        axis: int,
        position: float,
        *,
        soft_limit_min: float,
        soft_limit_max: float,
    ) -> None:
        self.move_absolute_multi(
            [axis],
            [position],
            soft_limits=[(soft_limit_min, soft_limit_max)],
        )

    def move_absolute_multi(
        self,
        axes: Iterable[int],
        positions: Iterable[float],
        *,
        soft_limits: Iterable[tuple[float, float]],
    ) -> None:
        axis_list = [self._axis(axis) for axis in axes]
        position_list = [float(value) for value in positions]
        limit_list = [(float(low), float(high)) for low, high in soft_limits]
        if not axis_list or not (len(axis_list) == len(position_list) == len(limit_list)):
            raise ConfigurationError("axes, positions, and soft_limits must have the same non-zero length")
        if len(set(axis_list)) != len(axis_list):
            raise ConfigurationError("Each axis can only appear once in a multi-axis movement")

        with self._lock:
            native, handle = self._connection()
            for axis, position, (low, high) in zip(axis_list, position_list, limit_list, strict=True):
                if low >= high:
                    raise ConfigurationError(f"Axis {axis} soft limit minimum must be below maximum")
                if not low <= position <= high:
                    raise SafetyError(
                        f"Axis {axis} target {position} is outside explicit software limits [{low}, {high}]"
                    )
                axis_type = native.get_int("ZAux_Direct_GetAtype", handle, axis)
                if axis_type != int(AxisType.ETHERCAT_CSP):
                    raise SafetyError(f"Axis {axis} must be in CSP mode (ATYPE 65), got {axis_type}")
                if not native.get_int("ZAux_Direct_GetAxisEnable", handle, axis):
                    raise SafetyError(f"Axis {axis} is not enabled")
            native.move_absolute(handle, axis_list, position_list)

    def move_relative(
        self,
        axis: int,
        distance: float,
        *,
        soft_limit_min: float,
        soft_limit_max: float,
    ) -> None:
        axis = self._axis(axis)
        distance = float(distance)
        low = float(soft_limit_min)
        high = float(soft_limit_max)
        if low >= high:
            raise ConfigurationError("Soft limit minimum must be below maximum")
        with self._lock:
            native, handle = self._connection()
            current = native.get_float("ZAux_Direct_GetDpos", handle, axis)
            target = current + distance
            if not low <= target <= high:
                raise SafetyError(
                    f"Axis {axis} relative target {target} is outside explicit software limits [{low}, {high}]"
                )
            axis_type = native.get_int("ZAux_Direct_GetAtype", handle, axis)
            if axis_type != int(AxisType.ETHERCAT_CSP):
                raise SafetyError(f"Axis {axis} must be in CSP mode (ATYPE 65), got {axis_type}")
            if not native.get_int("ZAux_Direct_GetAxisEnable", handle, axis):
                raise SafetyError(f"Axis {axis} is not enabled")
            native.move_relative(handle, axis, distance)

    def configure_torque_axis(
        self,
        axis: int,
        *,
        drive_profile: int,
        max_torque_per_mille: int,
        max_profile_velocity_raw: int,
        internal_speed_limit_rpm: int,
        positive_torque_limit_per_mille: int | None = None,
        negative_torque_limit_per_mille: int | None = None,
    ) -> None:
        axis = self._axis(axis)
        if drive_profile < 30:
            raise ConfigurationError("V2.1.4 requires DRIVE_PROFILE >= 30 for EtherCAT torque mode")
        _range("max_torque_per_mille", max_torque_per_mille, 1, 3000)
        _range("max_profile_velocity_raw", max_profile_velocity_raw, 1, 0x7FFFFFFF)
        _range("internal_speed_limit_rpm", internal_speed_limit_rpm, 1, 6000)
        positive = max_torque_per_mille if positive_torque_limit_per_mille is None else int(
            positive_torque_limit_per_mille
        )
        negative = max_torque_per_mille if negative_torque_limit_per_mille is None else int(
            negative_torque_limit_per_mille
        )
        _range("positive_torque_limit_per_mille", positive, 1, max_torque_per_mille)
        _range("negative_torque_limit_per_mille", negative, 1, max_torque_per_mille)

        with self._lock:
            native, handle = self._connection()
            self._require_disabled(native, handle, axis)
            native.set_parameter(handle, "DRIVE_PROFILE", axis, float(drive_profile))
            native.set_int("ZAux_Direct_SetAtype", handle, axis, int(AxisType.ETHERCAT_CST))
            native.write_sdo_axis(handle, axis, 0x607F, 0, int(SdoType.UINT32), max_profile_velocity_raw)
            native.write_sdo_axis(
                handle, axis, 0x2007, 0x14, int(SdoType.UINT16), internal_speed_limit_rpm
            )
            native.write_sdo_axis(
                handle, axis, 0x2007, 0x15, int(SdoType.UINT16), internal_speed_limit_rpm
            )
            native.write_sdo_axis(handle, axis, 0x6072, 0, int(SdoType.UINT16), max_torque_per_mille)
            native.write_sdo_axis(handle, axis, 0x60E0, 0, int(SdoType.UINT16), positive)
            native.write_sdo_axis(handle, axis, 0x60E1, 0, int(SdoType.UINT16), negative)
            native.set_int("ZAux_BusCmd_SetMaxDriveTorque", handle, axis, max_torque_per_mille)
            native.set_float("ZAux_Direct_SetDAC", handle, axis, 0.0)
            self._verify_torque_speed_limit_readback(
                native,
                handle,
                axis,
                max_profile_velocity_raw=max_profile_velocity_raw,
                positive_rpm=internal_speed_limit_rpm,
                negative_rpm=internal_speed_limit_rpm,
                context="configured",
            )

    def set_axis_enabled(self, axis: int, enabled: bool) -> None:
        axis = self._axis(axis)
        with self._lock:
            native, handle = self._connection()
            if enabled and native.get_int("ZAux_Direct_GetAtype", handle, axis) not in (
                int(AxisType.ETHERCAT_CSP),
                int(AxisType.ETHERCAT_CSV),
                int(AxisType.ETHERCAT_CST),
            ):
                raise SafetyError(f"Axis {axis} is not configured as an EtherCAT motion axis")
            native.set_int("ZAux_Direct_SetAxisEnable", handle, axis, int(enabled))

    def set_torque_per_mille(self, axis: int, target_per_mille: int, *, max_abs_per_mille: int) -> None:
        axis = self._axis(axis)
        _range("max_abs_per_mille", max_abs_per_mille, 1, 3000)
        if abs(int(target_per_mille)) > int(max_abs_per_mille):
            raise SafetyError(
                f"Requested torque {target_per_mille} per mille exceeds the software limit "
                f"{max_abs_per_mille} per mille"
            )
        with self._lock:
            native, handle = self._connection()
            axis_type = native.get_int("ZAux_Direct_GetAtype", handle, axis)
            if axis_type != int(AxisType.ETHERCAT_CST):
                raise SafetyError(f"Axis {axis} must be in CST mode (ATYPE 67), got {axis_type}")
            if target_per_mille and not native.get_int("ZAux_Direct_GetAxisEnable", handle, axis):
                raise SafetyError(f"Axis {axis} must be enabled before a non-zero torque command")
            native.set_float("ZAux_Direct_SetDAC", handle, axis, float(target_per_mille))

    def read_torque_command_path(self, axis: int) -> tuple[float, int]:
        """Read ECI3428 DAC and SV630N target torque 0x6071 together."""

        axis = self._axis(axis)
        with self._lock:
            native, handle = self._connection()
            controller_dac = native.get_float("ZAux_Direct_GetDAC", handle, axis)
            drive_target = native.read_sdo_axis(
                handle, axis, 0x6071, 0, int(SdoType.INT16)
            )
        return controller_dac, drive_target

    def zero_torque(self, axis: int, *, disable: bool = True) -> None:
        axis = self._axis(axis)
        with self._lock:
            native, handle = self._connection()
            native.set_float("ZAux_Direct_SetDAC", handle, axis, 0.0)
            if disable:
                native.set_int("ZAux_Direct_SetAxisEnable", handle, axis, 0)

    def stop_axis(self, axis: int, mode: int = 2) -> None:
        axis = self._axis(axis)
        if mode not in (0, 1, 2, 3):
            raise ConfigurationError("Cancel mode must be 0, 1, 2, or 3")
        with self._lock:
            native, handle = self._connection()
            native.cancel_axis(handle, axis, mode)

    def stop_all(self, axes: Iterable[int], mode: int = 2) -> None:
        for axis in axes:
            self.stop_axis(axis, mode)

    def read_drive_torque(self, axis: int, rated_torque_nm: float | None = None) -> TorqueReading:
        axis = self._axis(axis)
        with self._lock:
            native, handle = self._connection()
            raw = native.get_int("ZAux_BusCmd_GetDriveTorque", handle, axis)
        return TorqueReading(
            per_mille=raw,
            percent=raw / 10.0,
            newton_metre=None if rated_torque_nm is None else raw / 1000.0 * rated_torque_nm,
        )

    def read_drive_torques(
        self,
        axes: Iterable[int],
        rated_torque_nm: dict[int, float | None] | None = None,
    ) -> dict[int, TorqueReading]:
        """Read several drive torques under one controller lock for live plotting."""

        axis_list = [self._axis(axis) for axis in axes]
        ratings = rated_torque_nm or {}
        readings: dict[int, TorqueReading] = {}
        with self._lock:
            native, handle = self._connection()
            for axis in axis_list:
                raw = native.get_int("ZAux_BusCmd_GetDriveTorque", handle, axis)
                rating = ratings.get(axis)
                readings[axis] = TorqueReading(
                    per_mille=raw,
                    percent=raw / 10.0,
                    newton_metre=None if rating is None else raw / 1000.0 * rating,
                )
        return readings

    def read_torque_axis_configuration(self, axis: int) -> TorqueAxisConfiguration:
        """Snapshot every runtime value changed by :meth:`configure_torque_axis`."""

        axis = self._axis(axis)
        with self._lock:
            native, handle = self._connection()
            self._require_disabled(native, handle, axis)
            return TorqueAxisConfiguration(
                axis_type=native.get_int("ZAux_Direct_GetAtype", handle, axis),
                drive_profile=round(native.get_parameter(handle, "DRIVE_PROFILE", axis)),
                max_profile_velocity_raw=native.read_sdo_axis(
                    handle, axis, 0x607F, 0, int(SdoType.UINT32)
                ),
                internal_positive_speed_limit_rpm=native.read_sdo_axis(
                    handle, axis, 0x2007, 0x14, int(SdoType.UINT16)
                ),
                internal_negative_speed_limit_rpm=native.read_sdo_axis(
                    handle, axis, 0x2007, 0x15, int(SdoType.UINT16)
                ),
                max_torque_per_mille=native.read_sdo_axis(
                    handle, axis, 0x6072, 0, int(SdoType.UINT16)
                ),
                positive_torque_limit_per_mille=native.read_sdo_axis(
                    handle, axis, 0x60E0, 0, int(SdoType.UINT16)
                ),
                negative_torque_limit_per_mille=native.read_sdo_axis(
                    handle, axis, 0x60E1, 0, int(SdoType.UINT16)
                ),
                controller_max_drive_torque_per_mille=native.get_int(
                    "ZAux_BusCmd_GetMaxDriveTorque", handle, axis
                ),
            )

    def restore_torque_axis_configuration(
        self,
        axis: int,
        configuration: TorqueAxisConfiguration,
    ) -> None:
        """Restore a CST commissioning snapshot while the axis is disabled."""

        axis = self._axis(axis)
        with self._lock:
            native, handle = self._connection()
            self._require_disabled(native, handle, axis)
            native.set_float("ZAux_Direct_SetDAC", handle, axis, 0.0)
            native.write_sdo_axis(
                handle, axis, 0x607F, 0, int(SdoType.UINT32), configuration.max_profile_velocity_raw
            )
            native.write_sdo_axis(
                handle,
                axis,
                0x2007,
                0x14,
                int(SdoType.UINT16),
                configuration.internal_positive_speed_limit_rpm,
            )
            native.write_sdo_axis(
                handle,
                axis,
                0x2007,
                0x15,
                int(SdoType.UINT16),
                configuration.internal_negative_speed_limit_rpm,
            )
            native.write_sdo_axis(
                handle, axis, 0x6072, 0, int(SdoType.UINT16), configuration.max_torque_per_mille
            )
            native.write_sdo_axis(
                handle,
                axis,
                0x60E0,
                0,
                int(SdoType.UINT16),
                configuration.positive_torque_limit_per_mille,
            )
            native.write_sdo_axis(
                handle,
                axis,
                0x60E1,
                0,
                int(SdoType.UINT16),
                configuration.negative_torque_limit_per_mille,
            )
            native.set_int(
                "ZAux_BusCmd_SetMaxDriveTorque",
                handle,
                axis,
                configuration.controller_max_drive_torque_per_mille,
            )
            native.set_parameter(handle, "DRIVE_PROFILE", axis, float(configuration.drive_profile))
            native.set_int("ZAux_Direct_SetAtype", handle, axis, int(configuration.axis_type))
            self._verify_torque_speed_limit_readback(
                native,
                handle,
                axis,
                max_profile_velocity_raw=configuration.max_profile_velocity_raw,
                positive_rpm=configuration.internal_positive_speed_limit_rpm,
                negative_rpm=configuration.internal_negative_speed_limit_rpm,
                context="restored",
            )

    @staticmethod
    def _verify_torque_speed_limit_readback(
        native: NativeLibrary,
        handle: Handle,
        axis: int,
        *,
        max_profile_velocity_raw: int,
        positive_rpm: int,
        negative_rpm: int,
        context: str,
    ) -> None:
        actual_profile = native.read_sdo_axis(
            handle, axis, 0x607F, 0, int(SdoType.UINT32)
        )
        actual_positive = native.read_sdo_axis(
            handle, axis, 0x2007, 0x14, int(SdoType.UINT16)
        )
        actual_negative = native.read_sdo_axis(
            handle, axis, 0x2007, 0x15, int(SdoType.UINT16)
        )
        expected = (int(max_profile_velocity_raw), int(positive_rpm), int(negative_rpm))
        actual = (actual_profile, actual_positive, actual_negative)
        if actual != expected:
            raise SafetyError(
                f"Axis {axis} SV630N speed-limit readback mismatch after {context}: "
                f"expected 0x607F={expected[0]}, 0x2007:14={expected[1]} rpm, "
                f"0x2007:15={expected[2]} rpm; got 0x607F={actual[0]}, "
                f"0x2007:14={actual[1]} rpm, 0x2007:15={actual[2]} rpm"
            )

    def _connection(self) -> tuple[NativeLibrary, Handle]:
        if self._native is None or self._handle is None or not self._handle.value:
            raise NotConnectedError("Controller is not connected")
        return self._native, self._handle

    @staticmethod
    def _axis(axis: int) -> int:
        axis = int(axis)
        if not 0 <= axis <= 15:
            raise ConfigurationError(f"Axis {axis} is outside the ECI3428 virtual axis range 0..15")
        return axis

    @staticmethod
    def _require_disabled(native: NativeLibrary, handle: Handle, axis: int) -> None:
        if native.get_int("ZAux_Direct_GetAxisEnable", handle, axis):
            raise SafetyError(f"Axis {axis} must be disabled before changing mode or bus parameters")

    @staticmethod
    def _read_bus_node(
        native: NativeLibrary,
        handle: Handle,
        slot: int,
        node: int,
    ) -> BusNodeState:
        raw_status = native.get_node_status(handle, slot, node)
        node_info: dict[int, int | None] = {}
        for selector in (0, 1, 2, 3):
            try:
                node_info[selector] = native.get_node_info(handle, slot, node, selector)
            except ZMotionApiError:
                node_info[selector] = None
        return BusNodeState(
            slot=slot,
            node=node,
            raw_status=raw_status,
            exists=bool(raw_status & 0x01),
            communication_error=bool(raw_status & 0x02),
            node_error=bool(raw_status & 0x04),
            vendor_id=node_info[0],
            product_code=node_info[1],
            revision=node_info[2],
            alias=node_info[3],
        )


def _positive(name: str, value: float) -> None:
    if float(value) <= 0:
        raise ConfigurationError(f"{name} must be positive")


def _non_negative(name: str, value: float) -> None:
    if float(value) < 0:
        raise ConfigurationError(f"{name} must be non-negative")


def _range(name: str, value: int, lower: int, upper: int) -> None:
    if not lower <= int(value) <= upper:
        raise ConfigurationError(f"{name} must be in [{lower}, {upper}]")


def _torque_configuration_error(axis_type: int, drive_profile: int) -> str | None:
    if axis_type not in (
        int(AxisType.ETHERCAT_CSP),
        int(AxisType.ETHERCAT_CSV),
        int(AxisType.ETHERCAT_CST),
    ):
        return f"Torque feedback is invalid while ATYPE={axis_type}; expected 65, 66, or 67"
    if axis_type == int(AxisType.ETHERCAT_CSV) and drive_profile < 20:
        return f"Torque feedback is invalid for CSV with DRIVE_PROFILE={drive_profile}; expected >=20"
    if axis_type == int(AxisType.ETHERCAT_CST) and drive_profile < 30:
        return f"Torque feedback is invalid for CST with DRIVE_PROFILE={drive_profile}; expected >=30"
    return None
