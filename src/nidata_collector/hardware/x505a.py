from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal


X505A_MODEL = "X505A"
UNIT_ADDRESS = 10
DECIMAL_PLACES_ADDRESS = 12
WORD_ORDER_ADDRESS = 24
PROTOCOL_MODE_ADDRESS = 26
HARDWARE_ZERO_ADDRESS = 66
HARDWARE_FULL_SCALE_ADDRESS = 68
CALIBRATION_COEFFICIENT_ADDRESS = 70
ZERO_CODE_ADDRESS = 72
RANGE_ADDRESS = 74
NONLINEARITY_ENABLE_ADDRESS = 98
FORCE_VALUE_ADDRESS = 2000
COMMAND_ADDRESS = 3000
ZERO_COMMAND = 10

UNIT_NAMES = {
    0: "",
    1: "t",
    2: "kN",
    3: "kg",
    4: "lb",
    5: "N",
    6: "g",
    7: "N·m",
}

WordOrder = Literal["high_first", "low_first"]


class X505AError(Exception):
    """Base error for the X505A SDK."""


class X505AConfigurationError(X505AError):
    """Raised when local or device configuration is invalid."""


class X505AProtocolError(X505AError):
    """Raised when a Modbus frame or device response is invalid."""


class X505ATimeoutError(X505AProtocolError, TimeoutError):
    """Raised when the device does not return a complete response in time."""


@dataclass(frozen=True)
class X505AConfig:
    model: str = X505A_MODEL
    device_alias: str = "x505a_1"
    port: str = ""
    slave_id: int = 1
    baudrate: int = 19200
    data_bits: int = 8
    parity: str = "N"
    stop_bits: float = 1.0
    timeout_s: float = 0.5
    inter_frame_interval_s: float = 0.005
    backup_root: Path = Path("data/device_backups/x505a")


@dataclass(frozen=True)
class X505ADeviceFormat:
    word_order: WordOrder
    protocol_mode: int
    unit_code: int
    unit: str
    decimal_places: int


@dataclass(frozen=True)
class ForceReading:
    value: float
    raw_value: int
    unit: str
    decimal_places: int


def default_x505a_config_payload() -> dict[str, Any]:
    return config_to_json(X505AConfig())


def config_to_json(config: X505AConfig) -> dict[str, Any]:
    payload = asdict(config)
    payload["backup_root"] = str(config.backup_root)
    return payload


def load_x505a_config(path: Path) -> X505AConfig:
    if not path.exists():
        return X505AConfig()
    with path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise X505AConfigurationError(f"{path} must contain a JSON object.")

    default = X505AConfig()
    config = X505AConfig(
        model=_string(payload, "model", default.model),
        device_alias=_string(payload, "device_alias", default.device_alias),
        port=_string(payload, "port", default.port),
        slave_id=_integer(payload, "slave_id", default.slave_id),
        baudrate=_integer(payload, "baudrate", default.baudrate),
        data_bits=_integer(payload, "data_bits", default.data_bits),
        parity=_string(payload, "parity", default.parity).upper(),
        stop_bits=_number(payload, "stop_bits", default.stop_bits),
        timeout_s=_number(payload, "timeout_s", default.timeout_s),
        inter_frame_interval_s=_number(
            payload,
            "inter_frame_interval_s",
            default.inter_frame_interval_s,
        ),
        backup_root=Path(_string(payload, "backup_root", str(default.backup_root))),
    )
    validate_x505a_config(config, require_port=False)
    return config


def save_x505a_config(path: Path, config: X505AConfig) -> None:
    validate_x505a_config(config, require_port=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(path, config_to_json(config))


def validate_x505a_config(config: X505AConfig, *, require_port: bool = True) -> None:
    if config.model != X505A_MODEL:
        raise X505AConfigurationError(
            f"Only {X505A_MODEL} is supported, got {config.model!r}."
        )
    if not config.device_alias.strip():
        raise X505AConfigurationError("X505A device_alias must not be empty.")
    invalid_alias_chars = set('/\\:*?"<>|')
    if any(char in invalid_alias_chars for char in config.device_alias):
        raise X505AConfigurationError(
            "X505A device_alias must not contain path separator or reserved characters."
        )
    if require_port and not config.port.strip():
        raise X505AConfigurationError("X505A port must not be empty.")
    if not 1 <= config.slave_id <= 247:
        raise X505AConfigurationError("X505A slave_id must be in 1..247.")
    if config.baudrate <= 0:
        raise X505AConfigurationError("X505A baudrate must be positive.")
    if config.data_bits != 8:
        raise X505AConfigurationError("X505A data_bits must be 8.")
    if config.parity.upper() != "N":
        raise X505AConfigurationError("X505A parity must be N.")
    if float(config.stop_bits) != 1.0:
        raise X505AConfigurationError("X505A stop_bits must be 1.")
    if config.timeout_s <= 0:
        raise X505AConfigurationError("X505A timeout_s must be positive.")
    if config.inter_frame_interval_s < 0:
        raise X505AConfigurationError(
            "X505A inter_frame_interval_s must be non-negative."
        )
    if not str(config.backup_root).strip():
        raise X505AConfigurationError("X505A backup_root must not be empty.")


def build_force_channel_name(device_alias: str) -> str:
    alias = device_alias.strip()
    if not alias:
        raise X505AConfigurationError("X505A device_alias must not be empty.")
    return f"x505a/{alias}/force"


def modbus_crc16(payload: bytes) -> int:
    crc = 0xFFFF
    for byte in payload:
        crc ^= byte
        for _ in range(8):
            if crc & 0x0001:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc & 0xFFFF


def append_crc(payload: bytes) -> bytes:
    return payload + modbus_crc16(payload).to_bytes(2, byteorder="little")


def build_read_holding_registers_request(
    slave_id: int,
    start_address: int,
    register_count: int,
) -> bytes:
    _validate_uint8(slave_id, "slave_id")
    _validate_uint16(start_address, "start_address")
    if not 1 <= register_count <= 125:
        raise ValueError("register_count must be in 1..125.")
    payload = bytes((slave_id, 0x03))
    payload += start_address.to_bytes(2, byteorder="big")
    payload += register_count.to_bytes(2, byteorder="big")
    return append_crc(payload)


def build_write_multiple_registers_request(
    slave_id: int,
    start_address: int,
    registers: list[int] | tuple[int, ...],
) -> bytes:
    _validate_uint8(slave_id, "slave_id")
    _validate_uint16(start_address, "start_address")
    if not 1 <= len(registers) <= 123:
        raise ValueError("register count must be in 1..123.")
    payload = bytes((slave_id, 0x10))
    payload += start_address.to_bytes(2, byteorder="big")
    payload += len(registers).to_bytes(2, byteorder="big")
    payload += (len(registers) * 2).to_bytes(1, byteorder="big")
    for register in registers:
        _validate_uint16(register, "register")
        payload += register.to_bytes(2, byteorder="big")
    return append_crc(payload)


def parse_read_holding_registers_response(
    response: bytes,
    slave_id: int,
    register_count: int,
) -> list[int]:
    _verify_crc(response)
    _verify_slave_and_exception(response, slave_id)
    expected_length = 5 + register_count * 2
    if len(response) != expected_length:
        raise X505AProtocolError(
            f"Expected {expected_length} response bytes, got {len(response)}."
        )
    if response[1] != 0x03:
        raise X505AProtocolError(
            f"Expected function 0x03, got 0x{response[1]:02X}."
        )
    expected_byte_count = register_count * 2
    if response[2] != expected_byte_count:
        raise X505AProtocolError(
            f"Expected {expected_byte_count} data bytes, got {response[2]}."
        )
    return [
        int.from_bytes(response[offset : offset + 2], byteorder="big")
        for offset in range(3, 3 + expected_byte_count, 2)
    ]


def parse_write_multiple_registers_response(
    response: bytes,
    slave_id: int,
    start_address: int,
    register_count: int,
) -> None:
    _verify_crc(response)
    _verify_slave_and_exception(response, slave_id)
    if len(response) != 8:
        raise X505AProtocolError(f"Expected 8 response bytes, got {len(response)}.")
    if response[1] != 0x10:
        raise X505AProtocolError(
            f"Expected function 0x10, got 0x{response[1]:02X}."
        )
    returned_address = int.from_bytes(response[2:4], byteorder="big")
    returned_count = int.from_bytes(response[4:6], byteorder="big")
    if returned_address != start_address or returned_count != register_count:
        raise X505AProtocolError(
            "Write response does not match the requested address/register count."
        )


def registers_to_int32(
    registers: list[int] | tuple[int, int],
    word_order: WordOrder,
    *,
    signed: bool,
) -> int:
    if len(registers) != 2:
        raise ValueError("Exactly two registers are required for a 32-bit value.")
    first, second = registers
    _validate_uint16(first, "register")
    _validate_uint16(second, "register")
    high, low = (first, second) if word_order == "high_first" else (second, first)
    raw = (high << 16) | low
    if signed and raw & 0x80000000:
        return raw - 0x100000000
    return raw


def int32_to_registers(
    value: int,
    word_order: WordOrder,
    *,
    signed: bool,
) -> tuple[int, int]:
    if signed:
        if not -(1 << 31) <= value <= (1 << 31) - 1:
            raise ValueError("Signed 32-bit value is outside int32 range.")
        raw = value & 0xFFFFFFFF
    else:
        if not 0 <= value <= 0xFFFFFFFF:
            raise ValueError("Unsigned 32-bit value is outside uint32 range.")
        raw = value
    high = (raw >> 16) & 0xFFFF
    low = raw & 0xFFFF
    return (high, low) if word_order == "high_first" else (low, high)


class X505AClient:
    def __init__(self, config: X505AConfig) -> None:
        self.config = config
        self._serial: Any | None = None
        self._lock = threading.RLock()
        self._last_request_at = 0.0
        self._device_format: X505ADeviceFormat | None = None

    @property
    def is_open(self) -> bool:
        return self._serial is not None and bool(
            getattr(self._serial, "is_open", True)
        )

    @property
    def device_format(self) -> X505ADeviceFormat:
        if self._device_format is None:
            raise X505AProtocolError("X505A device format is not available.")
        return self._device_format

    def __enter__(self) -> "X505AClient":
        self.connect()
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()

    def connect(self) -> None:
        if self.is_open:
            return
        validate_x505a_config(self.config, require_port=True)
        try:
            import serial
        except ImportError as exc:
            raise X505AConfigurationError(
                "pyserial is required for X505A communication."
            ) from exc

        try:
            self._serial = serial.Serial(
                port=self.config.port,
                baudrate=self.config.baudrate,
                bytesize=self.config.data_bits,
                parity=self.config.parity,
                stopbits=self.config.stop_bits,
                timeout=self.config.timeout_s,
                write_timeout=self.config.timeout_s,
            )
            self._device_format = self._read_device_format()
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        serial_port = self._serial
        self._serial = None
        self._device_format = None
        if serial_port is not None:
            serial_port.close()

    def read_force(self) -> ForceReading:
        device_format = self.device_format
        raw_value = self.read_int32(FORCE_VALUE_ADDRESS, signed=True)
        return ForceReading(
            value=raw_value / (10**device_format.decimal_places),
            raw_value=raw_value,
            unit=device_format.unit,
            decimal_places=device_format.decimal_places,
        )

    def zero(self) -> ForceReading:
        self.write_int32(COMMAND_ADDRESS, ZERO_COMMAND, signed=True)
        time.sleep(0.15)
        return self.read_force()

    def backup_calibration_parameters(
        self,
        *,
        reason: str = "manual",
    ) -> Path:
        device_format = self.device_format
        register_values: dict[int, int] = {}
        for start_address, register_count in ((10, 66), (98, 124), (222, 38)):
            values = self.read_holding_registers(start_address, register_count)
            for offset, value in enumerate(values):
                register_values[start_address + offset] = value

        fields: list[tuple[str, int, bool]] = [
            ("UNIT", UNIT_ADDRESS, False),
            ("DCPT", DECIMAL_PLACES_ADDRESS, False),
            ("HDZ", HARDWARE_ZERO_ADDRESS, True),
            ("HDF", HARDWARE_FULL_SCALE_ADDRESS, False),
            ("CAL", CALIBRATION_COEFFICIENT_ADDRESS, False),
            ("ZEP", ZERO_CODE_ADDRESS, True),
            ("RAG", RANGE_ADDRESS, False),
            ("NL1", NONLINEARITY_ENABLE_ADDRESS, False),
        ]
        for index in range(1, 41):
            fields.append((f"U{index:02d}", 100 + (index - 1) * 4, True))
            fields.append((f"F{index:02d}", 102 + (index - 1) * 4, False))

        parameters: dict[str, Any] = {}
        for name, address, signed in fields:
            words = [register_values[address], register_values[address + 1]]
            parameters[name] = {
                "address": address,
                "signed": signed,
                "registers": words,
                "value": registers_to_int32(
                    words,
                    device_format.word_order,
                    signed=signed,
                ),
            }

        captured_at = datetime.now().astimezone()
        payload = {
            "schema_version": 1,
            "kind": "x505a_calibration_parameters",
            "captured_at": captured_at.isoformat(timespec="microseconds"),
            "reason": reason,
            "device": {
                "model": self.config.model,
                "device_alias": self.config.device_alias,
                "port": self.config.port,
                "slave_id": self.config.slave_id,
                "baudrate": self.config.baudrate,
                "data_bits": self.config.data_bits,
                "parity": self.config.parity,
                "stop_bits": self.config.stop_bits,
                "word_order": device_format.word_order,
                "protocol_mode": device_format.protocol_mode,
                "unit_code": device_format.unit_code,
                "unit": device_format.unit,
                "decimal_places": device_format.decimal_places,
            },
            "parameters": parameters,
        }
        destination = self.config.backup_root / self.config.device_alias
        destination.mkdir(parents=True, exist_ok=True)
        safe_reason = _safe_filename_part(reason)
        base = captured_at.strftime("%Y%m%dT%H%M%S_%f%z")
        path = _unique_path(destination / f"{base}_{safe_reason}.json")
        _atomic_write_json(path, payload)
        return path

    def read_int32(self, address: int, *, signed: bool) -> int:
        return registers_to_int32(
            self.read_holding_registers(address, 2),
            self.device_format.word_order,
            signed=signed,
        )

    def write_int32(self, address: int, value: int, *, signed: bool) -> None:
        registers = int32_to_registers(
            value,
            self.device_format.word_order,
            signed=signed,
        )
        self.write_multiple_registers(address, registers)

    def read_holding_registers(
        self,
        start_address: int,
        register_count: int,
    ) -> list[int]:
        request = build_read_holding_registers_request(
            self.config.slave_id,
            start_address,
            register_count,
        )
        with self._lock:
            self._write_request(request)
            header = self._read_exact(3)
            if header[1] & 0x80:
                response = header + self._read_exact(2)
            else:
                response = header + self._read_exact(header[2] + 2)
        return parse_read_holding_registers_response(
            response,
            self.config.slave_id,
            register_count,
        )

    def write_multiple_registers(
        self,
        start_address: int,
        registers: list[int] | tuple[int, ...],
    ) -> None:
        request = build_write_multiple_registers_request(
            self.config.slave_id,
            start_address,
            registers,
        )
        with self._lock:
            self._write_request(request)
            prefix = self._read_exact(2)
            if prefix[1] & 0x80:
                response = prefix + self._read_exact(3)
            else:
                response = prefix + self._read_exact(6)
        parse_write_multiple_registers_response(
            response,
            self.config.slave_id,
            start_address,
            len(registers),
        )

    def _read_device_format(self) -> X505ADeviceFormat:
        raw_word_order = self.read_holding_registers(WORD_ORDER_ADDRESS, 2)
        if raw_word_order == [0, 0] or raw_word_order == [0, 1]:
            word_order: WordOrder = "high_first"
        elif raw_word_order == [1, 0]:
            word_order = "low_first"
        else:
            raise X505AProtocolError(
                f"Cannot determine CHL word order from registers {raw_word_order!r}."
            )

        protocol_mode = registers_to_int32(
            self.read_holding_registers(PROTOCOL_MODE_ADDRESS, 2),
            word_order,
            signed=False,
        )
        if protocol_mode != 0:
            raise X505AConfigurationError(
                f"X505A PTC must be 0 (Modbus-RTU), got {protocol_mode}. "
                "The SDK will not change protocol mode automatically."
            )
        unit_code = registers_to_int32(
            self.read_holding_registers(UNIT_ADDRESS, 2),
            word_order,
            signed=False,
        )
        if unit_code not in UNIT_NAMES:
            raise X505AProtocolError(f"Unsupported X505A UNIT value: {unit_code}.")
        decimal_places = registers_to_int32(
            self.read_holding_registers(DECIMAL_PLACES_ADDRESS, 2),
            word_order,
            signed=False,
        )
        if not 0 <= decimal_places <= 5:
            raise X505AProtocolError(
                f"Unsupported X505A DCPT value: {decimal_places}."
            )
        return X505ADeviceFormat(
            word_order=word_order,
            protocol_mode=protocol_mode,
            unit_code=unit_code,
            unit=UNIT_NAMES[unit_code],
            decimal_places=decimal_places,
        )

    def _write_request(self, request: bytes) -> None:
        if not self.is_open or self._serial is None:
            raise X505AProtocolError("X505A serial port is not open.")
        elapsed = time.monotonic() - self._last_request_at
        remaining = self.config.inter_frame_interval_s - elapsed
        if remaining > 0:
            time.sleep(remaining)
        self._serial.reset_input_buffer()
        written = self._serial.write(request)
        if written != len(request):
            raise X505AProtocolError(
                f"X505A incomplete serial write: expected {len(request)} bytes, "
                f"wrote {written}."
            )
        self._serial.flush()
        self._last_request_at = time.monotonic()

    def _read_exact(self, count: int) -> bytes:
        if not self.is_open or self._serial is None:
            raise X505AProtocolError("X505A serial port is not open.")
        deadline = time.monotonic() + self.config.timeout_s
        chunks: list[bytes] = []
        received = 0
        while received < count:
            chunk = self._serial.read(count - received)
            if chunk:
                chunks.append(chunk)
                received += len(chunk)
                continue
            if time.monotonic() >= deadline:
                break
            time.sleep(0.001)
        response = b"".join(chunks)
        if len(response) != count:
            raise X505ATimeoutError(
                f"X505A response timeout on {self.config.port}: "
                f"expected {count} bytes, got {len(response)}."
            )
        return response


def _verify_crc(response: bytes) -> None:
    if len(response) < 5:
        raise X505AProtocolError("Response is too short for Modbus CRC.")
    received = int.from_bytes(response[-2:], byteorder="little")
    expected = modbus_crc16(response[:-2])
    if received != expected:
        raise X505AProtocolError(
            f"Modbus CRC mismatch: expected 0x{expected:04X}, got 0x{received:04X}."
        )


def _verify_slave_and_exception(response: bytes, slave_id: int) -> None:
    if response[0] != slave_id:
        raise X505AProtocolError(
            f"Expected slave ID {slave_id}, got {response[0]}."
        )
    if response[1] & 0x80:
        code = response[2] if len(response) > 2 else 0
        raise X505AProtocolError(f"Modbus exception 0x{code:02X}.")


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    os.replace(tmp_path, path)


def _unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    for index in range(1, 10_000):
        candidate = path.with_name(f"{path.stem}_{index:03d}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise X505AError(f"Unable to create a unique backup path under {path.parent}.")


def _safe_filename_part(value: str) -> str:
    safe = "".join(
        char if char.isalnum() or char in ("-", "_", ".") else "_"
        for char in value.strip()
    ).strip("._")
    return safe or "manual"


def _validate_uint8(value: int, label: str) -> None:
    if not 0 <= value <= 0xFF:
        raise ValueError(f"{label} must be in 0..255.")


def _validate_uint16(value: int, label: str) -> None:
    if not 0 <= value <= 0xFFFF:
        raise ValueError(f"{label} must be in 0..65535.")


def _string(payload: dict[str, Any], key: str, default: str) -> str:
    value = payload.get(key, default)
    if not isinstance(value, str):
        raise X505AConfigurationError(f"{key} must be a string.")
    return value.strip()


def _integer(payload: dict[str, Any], key: str, default: int) -> int:
    value = payload.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise X505AConfigurationError(f"{key} must be an integer.")
    return value


def _number(payload: dict[str, Any], key: str, default: float) -> float:
    value = payload.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise X505AConfigurationError(f"{key} must be a number.")
    return float(value)
