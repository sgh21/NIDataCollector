from __future__ import annotations

import ctypes
import os
import platform
import struct
from pathlib import Path
from types import TracebackType
from typing import Callable

from .errors import ConfigurationError, ZMotionApiError
from .models import ControllerInfo, SdoType, SystemSpecification


Handle = ctypes.c_void_p
IntPointer = ctypes.POINTER(ctypes.c_int)
FloatPointer = ctypes.POINTER(ctypes.c_float)


class NativeLibrary:
    """Typed ctypes adapter for the repository-local ZMotion x64 DLLs."""

    def __init__(self, dll_directory: Path | None = None) -> None:
        if platform.system() != "Windows":
            raise ConfigurationError("The bundled ZMotion library only supports Windows")
        if struct.calcsize("P") != 8:
            raise ConfigurationError("The bundled DLL is x64; start a 64-bit Python process")

        root = Path(__file__).resolve().parents[2]
        self.dll_directory = (dll_directory or root / "vendor" / "zmotion" / "windows" / "x64").resolve()
        zaux_path = self.dll_directory / "zauxdll.dll"
        zmotion_path = self.dll_directory / "zmotion.dll"
        for path in (zaux_path, zmotion_path):
            if not path.is_file():
                raise ConfigurationError(f"Required vendor DLL is missing: {path}")

        self._dll_search_handle = os.add_dll_directory(str(self.dll_directory))
        self._zmotion = ctypes.WinDLL(str(zmotion_path))
        self._dll = ctypes.WinDLL(str(zaux_path))
        self._bind_functions()

    def close_library(self) -> None:
        if self._dll_search_handle is not None:
            self._dll_search_handle.close()
            self._dll_search_handle = None

    def __enter__(self) -> "NativeLibrary":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close_library()

    def open_eth(self, ip_address: str) -> Handle:
        handle = Handle()
        self._check(
            "ZAux_OpenEth",
            self._dll.ZAux_OpenEth(ip_address.encode("ascii"), ctypes.byref(handle)),
        )
        if not handle.value:
            raise ConfigurationError("ZAux_OpenEth returned success without a valid controller handle")
        return handle

    def close(self, handle: Handle) -> None:
        self._check("ZAux_Close", self._dll.ZAux_Close(handle))

    def get_controller_info(self, handle: Handle) -> ControllerInfo:
        model = ctypes.create_string_buffer(128)
        firmware = ctypes.create_string_buffer(128)
        controller_id = ctypes.create_string_buffer(128)
        self._check(
            "ZAux_GetControllerInfo",
            self._dll.ZAux_GetControllerInfo(handle, model, firmware, controller_id),
        )
        return ControllerInfo(
            model=_decode(model.value),
            firmware=_decode(firmware.value),
            controller_id=_decode(controller_id.value),
        )

    def get_system_specification(self, handle: Handle) -> SystemSpecification:
        max_virtual_axes = ctypes.c_uint16()
        max_motor_axes = ctypes.c_uint8()
        io = (ctypes.c_uint8 * 4)()
        self._check(
            "ZAux_GetSysSpecification",
            self._dll.ZAux_GetSysSpecification(
                handle,
                ctypes.byref(max_virtual_axes),
                ctypes.byref(max_motor_axes),
                io,
            ),
        )
        return SystemSpecification(
            max_virtual_axes=int(max_virtual_axes.value),
            max_motor_axes=int(max_motor_axes.value),
            digital_inputs=int(io[0]),
            digital_outputs=int(io[1]),
            analog_inputs=int(io[2]),
            analog_outputs=int(io[3]),
        )

    def get_int(self, function: str, handle: Handle, axis: int) -> int:
        value = ctypes.c_int()
        call = getattr(self._dll, function)
        self._check(function, call(handle, ctypes.c_int(axis), ctypes.byref(value)))
        return int(value.value)

    def set_int(self, function: str, handle: Handle, axis: int, value: int) -> None:
        call = getattr(self._dll, function)
        self._check(function, call(handle, ctypes.c_int(axis), ctypes.c_int(value)))

    def get_float(self, function: str, handle: Handle, axis: int) -> float:
        value = ctypes.c_float()
        call = getattr(self._dll, function)
        self._check(function, call(handle, ctypes.c_int(axis), ctypes.byref(value)))
        return float(value.value)

    def set_float(self, function: str, handle: Handle, axis: int, value: float) -> None:
        call = getattr(self._dll, function)
        self._check(function, call(handle, ctypes.c_int(axis), ctypes.c_float(value)))

    def get_parameter(self, handle: Handle, name: str, axis: int) -> float:
        value = ctypes.c_float()
        self._check(
            "ZAux_Direct_GetParam",
            self._dll.ZAux_Direct_GetParam(
                handle,
                name.encode("ascii"),
                ctypes.c_int(axis),
                ctypes.byref(value),
            ),
        )
        return float(value.value)

    def get_bus_init_status(self, handle: Handle) -> bool:
        value = ctypes.c_int()
        self._check(
            "ZAux_BusCmd_GetInitStatus",
            self._dll.ZAux_BusCmd_GetInitStatus(handle, ctypes.byref(value)),
        )
        return bool(value.value)

    def get_node_count(self, handle: Handle, slot: int = 0) -> int:
        value = ctypes.c_int()
        self._check(
            "ZAux_BusCmd_GetNodeNum",
            self._dll.ZAux_BusCmd_GetNodeNum(handle, ctypes.c_int(slot), ctypes.byref(value)),
        )
        return int(value.value)

    def get_node_status(self, handle: Handle, slot: int, node: int) -> int:
        value = ctypes.c_uint32()
        self._check(
            "ZAux_BusCmd_GetNodeStatus",
            self._dll.ZAux_BusCmd_GetNodeStatus(
                handle,
                ctypes.c_uint32(slot),
                ctypes.c_uint32(node),
                ctypes.byref(value),
            ),
        )
        return int(value.value)

    def get_node_info(self, handle: Handle, slot: int, node: int, selector: int) -> int:
        value = ctypes.c_int()
        self._check(
            "ZAux_BusCmd_GetNodeInfo",
            self._dll.ZAux_BusCmd_GetNodeInfo(
                handle,
                ctypes.c_int(slot),
                ctypes.c_int(node),
                ctypes.c_int(selector),
                ctypes.byref(value),
            ),
        )
        return int(value.value)

    def stop_bus(self, handle: Handle, slot: int) -> str:
        return self._fixed_bus_command(handle, "SLOT_STOP", slot)

    def scan_bus(self, handle: Handle, slot: int) -> str:
        return self._fixed_bus_command(handle, "SLOT_SCAN", slot)

    def start_bus(self, handle: Handle, slot: int) -> str:
        return self._fixed_bus_command(handle, "SLOT_START", slot)

    def set_parameter(self, handle: Handle, name: str, axis: int, value: float) -> None:
        self._check(
            "ZAux_Direct_SetParam",
            self._dll.ZAux_Direct_SetParam(
                handle,
                name.encode("ascii"),
                ctypes.c_int(axis),
                ctypes.c_float(value),
            ),
        )

    def move_absolute(self, handle: Handle, axes: list[int], positions: list[float]) -> None:
        axis_array = (ctypes.c_int * len(axes))(*axes)
        position_array = (ctypes.c_float * len(positions))(*positions)
        self._check(
            "ZAux_Direct_MoveAbs",
            self._dll.ZAux_Direct_MoveAbs(handle, len(axes), axis_array, position_array),
        )

    def move_relative(self, handle: Handle, axis: int, distance: float) -> None:
        self._check(
            "ZAux_Direct_Single_Move",
            self._dll.ZAux_Direct_Single_Move(
                handle,
                ctypes.c_int(axis),
                ctypes.c_float(distance),
            ),
        )

    def cancel_axis(self, handle: Handle, axis: int, mode: int) -> None:
        self._check(
            "ZAux_Direct_Single_Cancel",
            self._dll.ZAux_Direct_Single_Cancel(handle, ctypes.c_int(axis), ctypes.c_int(mode)),
        )

    def read_sdo_axis(self, handle: Handle, axis: int, index: int, subindex: int, data_type: int) -> int:
        value = ctypes.c_int32()
        self._check(
            "ZAux_BusCmd_SDOReadAxis",
            self._dll.ZAux_BusCmd_SDOReadAxis(
                handle,
                ctypes.c_uint32(axis),
                ctypes.c_uint32(index),
                ctypes.c_uint32(subindex),
                ctypes.c_uint32(data_type),
                ctypes.byref(value),
            ),
        )
        return _normalise_sdo_value(value.value, data_type)

    def read_sdo_node(
        self,
        handle: Handle,
        slot: int,
        node: int,
        index: int,
        subindex: int,
        data_type: int,
    ) -> int:
        """Read one SDO directly from a bus node without requiring an axis mapping."""
        value = ctypes.c_int32()
        self._check(
            "ZAux_BusCmd_SDORead",
            self._dll.ZAux_BusCmd_SDORead(
                handle,
                ctypes.c_uint32(slot),
                ctypes.c_uint32(node),
                ctypes.c_uint32(index),
                ctypes.c_uint32(subindex),
                ctypes.c_uint32(data_type),
                ctypes.byref(value),
            ),
        )
        return _normalise_sdo_value(value.value, data_type)

    def write_sdo_axis(
        self,
        handle: Handle,
        axis: int,
        index: int,
        subindex: int,
        data_type: int,
        value: int,
    ) -> None:
        self._check(
            "ZAux_BusCmd_SDOWriteAxis",
            self._dll.ZAux_BusCmd_SDOWriteAxis(
                handle,
                ctypes.c_uint32(axis),
                ctypes.c_uint32(index),
                ctypes.c_uint32(subindex),
                ctypes.c_uint32(data_type),
                ctypes.c_int32(value),
            ),
        )

    def _fixed_bus_command(self, handle: Handle, operation: str, slot: int) -> str:
        """Run one hard-coded bus lifecycle command without exposing a raw command API."""
        if operation not in {"SLOT_STOP", "SLOT_SCAN", "SLOT_START"}:
            raise ConfigurationError(f"Unsupported fixed bus command: {operation}")
        if int(slot) < 0:
            raise ConfigurationError("Bus slot must be non-negative")
        response = ctypes.create_string_buffer(2048)
        command_text = f"{operation}({int(slot)})"
        command = command_text.encode("ascii")
        self._check(
            f"ZAux_Execute[{command_text}]",
            self._dll.ZAux_Execute(
                handle,
                command,
                response,
                ctypes.c_uint32(len(response)),
            ),
        )
        return _decode(response.value)

    def _bind_functions(self) -> None:
        c_char_pointer = ctypes.POINTER(ctypes.c_char)
        c_uint8_pointer = ctypes.POINTER(ctypes.c_uint8)
        bind: Callable[[str, list[object]], None] = self._bind

        bind("ZAux_OpenEth", [ctypes.c_char_p, ctypes.POINTER(Handle)])
        bind("ZAux_Close", [Handle])
        bind("ZAux_GetControllerInfo", [Handle, c_char_pointer, c_char_pointer, c_char_pointer])
        bind(
            "ZAux_GetSysSpecification",
            [Handle, ctypes.POINTER(ctypes.c_uint16), c_uint8_pointer, c_uint8_pointer],
        )
        bind("ZAux_Direct_SetParam", [Handle, ctypes.c_char_p, ctypes.c_int, ctypes.c_float])
        bind("ZAux_Direct_GetParam", [Handle, ctypes.c_char_p, ctypes.c_int, FloatPointer])
        bind("ZAux_BusCmd_GetInitStatus", [Handle, IntPointer])
        bind("ZAux_BusCmd_GetNodeNum", [Handle, ctypes.c_int, IntPointer])
        bind("ZAux_BusCmd_GetNodeInfo", [Handle, ctypes.c_int, ctypes.c_int, ctypes.c_int, IntPointer])
        bind("ZAux_Execute", [Handle, ctypes.c_char_p, c_char_pointer, ctypes.c_uint32])
        bind(
            "ZAux_BusCmd_GetNodeStatus",
            [Handle, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)],
        )

        for name in (
            "ZAux_Direct_GetAtype",
            "ZAux_Direct_GetAxisAddress",
            "ZAux_Direct_GetAxisEnable",
            "ZAux_Direct_GetAxisStatus",
            "ZAux_Direct_GetIfIdle",
            "ZAux_BusCmd_GetDriveTorque",
            "ZAux_BusCmd_GetMaxDriveTorque",
        ):
            bind(name, [Handle, ctypes.c_int, IntPointer])

        for name in (
            "ZAux_Direct_SetAtype",
            "ZAux_Direct_SetAxisAddress",
            "ZAux_Direct_SetAxisEnable",
            "ZAux_BusCmd_SetMaxDriveTorque",
        ):
            bind(name, [Handle, ctypes.c_int, ctypes.c_int])

        for name in (
            "ZAux_Direct_GetUnits",
            "ZAux_Direct_GetSpeed",
            "ZAux_Direct_GetAccel",
            "ZAux_Direct_GetDecel",
            "ZAux_Direct_GetDpos",
            "ZAux_Direct_GetMpos",
            "ZAux_Direct_GetMspeed",
            "ZAux_Direct_GetDAC",
        ):
            bind(name, [Handle, ctypes.c_int, FloatPointer])

        for name in (
            "ZAux_Direct_SetUnits",
            "ZAux_Direct_SetSpeed",
            "ZAux_Direct_SetAccel",
            "ZAux_Direct_SetDecel",
            "ZAux_Direct_SetFastDec",
            "ZAux_Direct_SetDpos",
            "ZAux_Direct_SetMpos",
            "ZAux_Direct_SetDAC",
        ):
            bind(name, [Handle, ctypes.c_int, ctypes.c_float])

        bind(
            "ZAux_Direct_MoveAbs",
            [Handle, ctypes.c_int, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_float)],
        )
        bind("ZAux_Direct_Single_Move", [Handle, ctypes.c_int, ctypes.c_float])
        bind("ZAux_Direct_Single_Cancel", [Handle, ctypes.c_int, ctypes.c_int])
        bind(
            "ZAux_BusCmd_SDORead",
            [
                Handle,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.POINTER(ctypes.c_int32),
            ],
        )
        bind(
            "ZAux_BusCmd_SDOReadAxis",
            [
                Handle,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.POINTER(ctypes.c_int32),
            ],
        )
        bind(
            "ZAux_BusCmd_SDOWriteAxis",
            [
                Handle,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_int32,
            ],
        )

    def _bind(self, name: str, argument_types: list[object]) -> None:
        try:
            function = getattr(self._dll, name)
        except AttributeError as exc:
            raise ConfigurationError(f"Bundled zauxdll.dll does not export {name}") from exc
        function.argtypes = argument_types
        function.restype = ctypes.c_int32

    @staticmethod
    def _check(function: str, return_code: int) -> None:
        if int(return_code) != 0:
            raise ZMotionApiError(function, int(return_code))


def _decode(value: bytes) -> str:
    for encoding in ("utf-8", "gb18030", "ascii"):
        try:
            return value.decode(encoding).strip("\x00 ")
        except UnicodeDecodeError:
            continue
    return value.decode("latin-1", errors="replace").strip("\x00 ")


def _normalise_sdo_value(value: int, data_type: int) -> int:
    """Interpret the DLL's int32 storage according to the requested SDO type."""
    kind = SdoType(data_type)
    if kind is SdoType.BOOL:
        return int(bool(value))
    if kind is SdoType.UINT8:
        return value & 0xFF
    if kind is SdoType.UINT16:
        return value & 0xFFFF
    if kind is SdoType.UINT32:
        return value & 0xFFFFFFFF
    if kind is SdoType.INT8:
        raw = value & 0xFF
        return raw - 0x100 if raw & 0x80 else raw
    if kind is SdoType.INT16:
        raw = value & 0xFFFF
        return raw - 0x10000 if raw & 0x8000 else raw
    return int(value)
