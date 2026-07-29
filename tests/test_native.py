from __future__ import annotations

import ctypes
import unittest

from lpmc.native import Handle, NativeLibrary


class _FakeDll:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def ZAux_Execute(
        self,
        _handle: Handle,
        command: bytes,
        _response: ctypes.Array[ctypes.c_char],
        _response_length: ctypes.c_uint32,
    ) -> int:
        self.calls.append(command.decode("ascii"))
        return 0


class FixedBusCommandTests(unittest.TestCase):
    def test_bus_lifecycle_uses_buffered_execute_with_allowlisted_commands(self) -> None:
        native = object.__new__(NativeLibrary)
        fake = _FakeDll()
        native._dll = fake  # type: ignore[attr-defined]
        handle = Handle(1)

        native.stop_bus(handle, 0)
        native.scan_bus(handle, 0)
        native.start_bus(handle, 0)

        self.assertEqual(fake.calls, ["SLOT_STOP(0)", "SLOT_SCAN(0)", "SLOT_START(0)"])


if __name__ == "__main__":
    unittest.main()
