from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nidata_collector.hardware.x505a import (
    COMMAND_ADDRESS,
    ForceReading,
    UNIT_NAMES,
    X505AClient,
    X505AConfig,
    X505AConfigurationError,
    X505ADeviceFormat,
    X505AProtocolError,
    X505ATimeoutError,
    append_crc,
    build_read_holding_registers_request,
    build_write_multiple_registers_request,
    int32_to_registers,
    load_x505a_config,
    parse_read_holding_registers_response,
    registers_to_int32,
    save_x505a_config,
)


def read_response(slave_id: int, registers: list[int]) -> bytes:
    payload = bytes((slave_id, 0x03, len(registers) * 2))
    for register in registers:
        payload += register.to_bytes(2, byteorder="big")
    return append_crc(payload)


def write_response(slave_id: int, address: int, register_count: int) -> bytes:
    payload = bytes((slave_id, 0x10))
    payload += address.to_bytes(2, byteorder="big")
    payload += register_count.to_bytes(2, byteorder="big")
    return append_crc(payload)


class ScriptedSerial:
    def __init__(self, responses: list[bytes]) -> None:
        self.responses = list(responses)
        self.buffer = b""
        self.frames: list[bytes] = []
        self.is_open = True

    def reset_input_buffer(self) -> None:
        self.buffer = b""

    def write(self, frame: bytes) -> int:
        self.frames.append(frame)
        if not self.responses:
            raise AssertionError("No scripted response remains.")
        self.buffer = self.responses.pop(0)
        return len(frame)

    def flush(self) -> None:
        return

    def read(self, count: int) -> bytes:
        chunk = self.buffer[:count]
        self.buffer = self.buffer[count:]
        return chunk

    def close(self) -> None:
        self.is_open = False


class X505AProtocolTests(unittest.TestCase):
    def test_manual_read_force_request_matches_documented_frame(self) -> None:
        frame = build_read_holding_registers_request(1, 2000, 2)
        self.assertEqual(frame, bytes.fromhex("01 03 07 D0 00 02 C4 86"))

    def test_manual_zero_request_matches_documented_frame(self) -> None:
        frame = build_write_multiple_registers_request(1, COMMAND_ADDRESS, [0, 10])
        self.assertEqual(
            frame,
            bytes.fromhex("01 10 0B B8 00 02 04 00 00 00 0A 0A 4A"),
        )
        self.assertNotIn(bytes.fromhex("0B BA"), frame)
        self.assertNotIn(bytes.fromhex("00 00 00 14"), frame)

    def test_manual_read_response_is_parsed(self) -> None:
        response = bytes.fromhex("01 03 04 00 00 03 E8 FA 8D")
        self.assertEqual(
            parse_read_holding_registers_response(response, 1, 2),
            [0, 1000],
        )

    def test_signed_int32_and_word_order_round_trip(self) -> None:
        for word_order in ("high_first", "low_first"):
            registers = int32_to_registers(-123456, word_order, signed=True)
            self.assertEqual(
                registers_to_int32(registers, word_order, signed=True),
                -123456,
            )

    def test_crc_and_modbus_exception_are_reported(self) -> None:
        bad_crc = bytearray(read_response(1, [0, 1]))
        bad_crc[-1] ^= 0xFF
        with self.assertRaisesRegex(X505AProtocolError, "CRC mismatch"):
            parse_read_holding_registers_response(bytes(bad_crc), 1, 2)

        exception_response = append_crc(bytes((1, 0x83, 0x02)))
        with self.assertRaisesRegex(X505AProtocolError, "exception 0x02"):
            parse_read_holding_registers_response(exception_response, 1, 2)


class X505AClientTests(unittest.TestCase):
    def test_config_round_trip_preserves_sdk_settings(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            path = Path(temporary_dir) / "x505a.json"
            config = X505AConfig(
                device_alias="press_force",
                port="COM12",
                slave_id=7,
                baudrate=38400,
                timeout_s=0.75,
                inter_frame_interval_s=0.01,
                backup_root=Path("custom/backups"),
            )

            save_x505a_config(path, config)

            self.assertEqual(load_x505a_config(path), config)

    def test_all_units_and_both_word_orders_are_detected(self) -> None:
        client = X505AClient(X505AConfig(port="COM_TEST"))
        for word_order in ("high_first", "low_first"):
            for unit_code, unit in UNIT_NAMES.items():
                responses = [
                    [0, 0] if word_order == "high_first" else [1, 0],
                    list(
                        int32_to_registers(
                            0,
                            word_order,
                            signed=False,
                        )
                    ),
                    list(
                        int32_to_registers(
                            unit_code,
                            word_order,
                            signed=False,
                        )
                    ),
                    list(
                        int32_to_registers(
                            3,
                            word_order,
                            signed=False,
                        )
                    ),
                ]
                with patch.object(
                    client,
                    "read_holding_registers",
                    side_effect=responses,
                ):
                    device_format = client._read_device_format()
                self.assertEqual(device_format.word_order, word_order)
                self.assertEqual(device_format.unit_code, unit_code)
                self.assertEqual(device_format.unit, unit)
                self.assertEqual(device_format.decimal_places, 3)

    def test_connect_rejects_non_modbus_ptc_without_writing(self) -> None:
        serial_port = ScriptedSerial(
            [
                read_response(1, [0, 0]),
                read_response(1, [0, 1]),
            ]
        )
        config = X505AConfig(port="COM_TEST", inter_frame_interval_s=0.0)
        client = X505AClient(config)

        with patch("serial.Serial", return_value=serial_port):
            with self.assertRaisesRegex(X505AConfigurationError, "PTC must be 0"):
                client.connect()

        self.assertTrue(serial_port.frames)
        self.assertTrue(all(frame[1] == 0x03 for frame in serial_port.frames))

    def test_read_force_and_zero_return_engineering_value(self) -> None:
        serial_port = ScriptedSerial(
            [
                read_response(1, [0, 0]),
                read_response(1, [0, 0]),
                read_response(1, [0, 3]),
                read_response(1, [0, 2]),
                read_response(1, [0xFFFF, 0xFB2E]),
                write_response(1, COMMAND_ADDRESS, 2),
                read_response(1, [0, 12]),
            ]
        )
        config = X505AConfig(port="COM_TEST", inter_frame_interval_s=0.0)

        with (
            patch("serial.Serial", return_value=serial_port),
            patch("nidata_collector.hardware.x505a.time.sleep"),
        ):
            with X505AClient(config) as client:
                reading = client.read_force()
                zeroed = client.zero()

        self.assertEqual(
            reading,
            ForceReading(
                value=-12.34,
                raw_value=-1234,
                unit="kg",
                decimal_places=2,
            ),
        )
        self.assertEqual(zeroed.value, 0.12)
        write_frames = [frame for frame in serial_port.frames if frame[1] == 0x10]
        self.assertEqual(len(write_frames), 1)
        self.assertEqual(write_frames[0][2:4], COMMAND_ADDRESS.to_bytes(2, "big"))
        self.assertEqual(write_frames[0][7:11], bytes.fromhex("00 00 00 0A"))

    def test_timeout_and_short_serial_write_are_reported(self) -> None:
        timeout_serial = ScriptedSerial([b""])
        timeout_client = X505AClient(
            X505AConfig(
                port="COM_TEST",
                timeout_s=0.001,
                inter_frame_interval_s=0.0,
            )
        )
        timeout_client._serial = timeout_serial
        with self.assertRaises(X505ATimeoutError):
            timeout_client.read_holding_registers(2000, 2)

        short_write_serial = ScriptedSerial([read_response(1, [0, 1])])
        short_write_client = X505AClient(
            X505AConfig(port="COM_TEST", inter_frame_interval_s=0.0)
        )
        short_write_client._serial = short_write_serial
        with patch.object(
            short_write_serial,
            "write",
            return_value=7,
        ):
            with self.assertRaisesRegex(
                X505AProtocolError,
                "incomplete serial write",
            ):
                short_write_client.read_holding_registers(2000, 2)

    def test_manual_backup_is_complete_and_never_overwrites(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            config = X505AConfig(
                port="COM_TEST",
                backup_root=Path(temporary_dir),
            )
            client = X505AClient(config)
            client._device_format = X505ADeviceFormat(
                word_order="high_first",
                protocol_mode=0,
                unit_code=3,
                unit="kg",
                decimal_places=2,
            )
            values: dict[int, int] = {}

            def set_int32(address: int, value: int, *, signed: bool) -> None:
                first, second = int32_to_registers(
                    value,
                    "high_first",
                    signed=signed,
                )
                values[address] = first
                values[address + 1] = second

            set_int32(10, 3, signed=False)
            set_int32(12, 2, signed=False)
            set_int32(66, -25, signed=True)
            set_int32(68, 5000, signed=False)
            set_int32(70, 4998, signed=False)
            set_int32(72, -100, signed=True)
            set_int32(74, 5000, signed=False)
            set_int32(98, 1, signed=False)
            for index in range(1, 41):
                set_int32(100 + (index - 1) * 4, -index, signed=True)
                set_int32(102 + (index - 1) * 4, 10000 + index, signed=False)

            def read_registers(start_address: int, register_count: int) -> list[int]:
                return [
                    values.get(start_address + offset, 0)
                    for offset in range(register_count)
                ]

            with patch.object(
                client,
                "read_holding_registers",
                side_effect=read_registers,
            ):
                first_path = client.backup_calibration_parameters(reason="manual")
                second_path = client.backup_calibration_parameters(reason="manual")

            self.assertNotEqual(first_path, second_path)
            payload = json.loads(first_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["parameters"]["HDZ"]["value"], -25)
            self.assertEqual(payload["parameters"]["ZEP"]["value"], -100)
            self.assertEqual(payload["parameters"]["U40"]["value"], -40)
            self.assertEqual(payload["parameters"]["F40"]["value"], 10040)
            self.assertEqual(len(payload["parameters"]), 88)


if __name__ == "__main__":
    unittest.main()
