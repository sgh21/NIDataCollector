from __future__ import annotations

import unittest
from unittest.mock import patch

from nidata_collector.hardware.spindle import (
    SpindleDevice,
    SpindleProtocolError,
    SpindleSerialConfig,
    SpindleSerialProtocol,
    default_spindle_config,
)


class RecordingProtocol:
    def __init__(self) -> None:
        self.writes: list[tuple[int, int, int]] = []

    def write_value(self, address: int, value: int, opcode: int) -> None:
        self.writes.append((address, value, opcode))


class FakeSerial:
    def __init__(self, *, short_write: bool = False) -> None:
        self.is_open = True
        self.short_write = short_write
        self.frames: list[bytes] = []

    def write(self, frame: bytes) -> int:
        self.frames.append(frame)
        return len(frame) - 1 if self.short_write else len(frame)

    def flush(self) -> None:
        return


class SpindleDeviceTests(unittest.TestCase):
    def test_running_speed_change_only_writes_new_setpoint(self) -> None:
        config = default_spindle_config()
        device = SpindleDevice(config)
        protocol = RecordingProtocol()
        device.protocol = protocol

        device.set_speed_rpm(500, prepare=True)
        protocol.writes.clear()
        device.set_speed_rpm(1000, prepare=False)

        self.assertEqual(
            protocol.writes,
            [
                (
                    config.control.speed_setpoint_address,
                    1000,
                    config.control.speed_setpoint_opcode,
                )
            ],
        )
        self.assertEqual(device.target_rpm, 1000)

    def test_keepalive_still_reasserts_run_enable_and_target(self) -> None:
        config = default_spindle_config()
        device = SpindleDevice(config)
        protocol = RecordingProtocol()
        device.protocol = protocol
        device.set_speed_rpm(500, prepare=True)
        protocol.writes.clear()

        self.assertTrue(device.keepalive())

        self.assertEqual(
            protocol.writes,
            [
                (
                    config.control.run_enable_address,
                    config.control.run_enable_value,
                    config.control.run_enable_opcode,
                ),
                (
                    config.control.speed_setpoint_address,
                    500,
                    config.control.speed_setpoint_opcode,
                ),
            ],
        )


class SpindleSerialProtocolTests(unittest.TestCase):
    def test_incomplete_frame_write_raises_protocol_error(self) -> None:
        protocol = SpindleSerialProtocol(
            SpindleSerialConfig(inter_frame_interval_s=0.0)
        )
        protocol._serial = FakeSerial(short_write=True)

        with self.assertRaisesRegex(SpindleProtocolError, "incomplete serial write"):
            protocol.write_value(0x0008, 500, 0x77)

    def test_consecutive_frames_respect_configured_interval(self) -> None:
        protocol = SpindleSerialProtocol(
            SpindleSerialConfig(inter_frame_interval_s=0.02)
        )
        protocol._serial = FakeSerial()

        with (
            patch(
                "nidata_collector.hardware.spindle.time.monotonic",
                side_effect=[0.0, 0.005, 0.02],
            ),
            patch("nidata_collector.hardware.spindle.time.sleep") as sleep,
        ):
            protocol.write_value(0x0008, 500, 0x77)
            protocol.write_value(0x0008, 1000, 0x77)

        sleep.assert_called_once_with(0.015)


if __name__ == "__main__":
    unittest.main()
