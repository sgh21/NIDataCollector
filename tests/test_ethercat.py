from __future__ import annotations

import unittest
from dataclasses import replace
from pathlib import Path

from lpmc import AxisState, BusNodeState, BusState, SafetyError, TorqueReading
from lpmc.config import MachineConfig
from lpmc.ethercat import ensure_ethercat_ready


ROOT = Path(__file__).resolve().parents[1]
CONFIG = MachineConfig.load(ROOT / "config" / "machine.toml")


class FakeBusController:
    def __init__(self, *, ready: bool = False) -> None:
        self.phase = "ready" if ready else "boot"
        self.master = False
        self.enabled = [False, False, False]
        self.axis_type = [65, 65, 65] if ready else [0, 0, 0]
        self.axis_address = [1, 2, 3] if ready else [0, 0, 0]
        self.drive_profile = [30, 30, 30] if ready else [0, 0, 0]
        self.identity_ok = True
        self.scan_count = 3
        self.writes: list[str] = []

    def read_bus_state(self, slot: int = 0, expected_nodes: int | None = None) -> BusState:
        count = 3 if self.phase in {"scanned", "ready"} else 1
        if self.phase == "scanned":
            count = self.scan_count
        raw_status = 1 if self.phase == "ready" else 3
        nodes = tuple(self._node(node, raw_status) for node in range(count))
        return BusState(slot, None, count, nodes)

    def read_axes(self, axes: tuple[int, ...]) -> list[AxisState]:
        return [
            AxisState(
                axis=axis,
                axis_type=self.axis_type[axis],
                axis_address=self.axis_address[axis],
                enabled=self.enabled[axis],
                idle=True,
                command_position=0.0,
                feedback_position=0.0,
                feedback_speed=0.0,
                status_word=0,
                drive_profile=self.drive_profile[axis],
                torque=TorqueReading(0, 0.0, None),
            )
            for axis in axes
        ]

    def master_enabled(self) -> bool:
        return self.master

    def stop_bus(self, slot: int = 0) -> str:
        self.writes.append(f"stop:{slot}")
        self.phase = "stopped"
        return ""

    def scan_bus(self, slot: int = 0) -> str:
        self.writes.append(f"scan:{slot}")
        self.phase = "scanned"
        return ""

    def configure_ethercat_axis(
        self,
        axis: int,
        *,
        axis_address: int,
        axis_type: int,
        drive_profile: int,
    ) -> None:
        self.writes.append(f"map:{axis}:{axis_address}:{axis_type}:{drive_profile}")
        self.axis_address[axis] = axis_address
        self.axis_type[axis] = axis_type
        self.drive_profile[axis] = drive_profile

    def start_bus(self, slot: int = 0) -> str:
        self.writes.append(f"start:{slot}")
        self.phase = "ready"
        return ""

    def set_axis_enabled(self, axis: int, enabled: bool) -> None:
        self.writes.append(f"enable:{axis}:{int(enabled)}")
        self.enabled[axis] = enabled

    def set_master_enabled(self, enabled: bool) -> None:
        self.writes.append(f"wdog:{int(enabled)}")
        self.master = enabled

    def _node(self, node: int, raw_status: int) -> BusNodeState:
        product = CONFIG.ethercat.product_code if self.identity_ok else 0xDEADBEEF
        return BusNodeState(
            slot=0,
            node=node,
            raw_status=raw_status,
            exists=True,
            communication_error=raw_status == 3,
            node_error=False,
            vendor_id=CONFIG.ethercat.vendor_id,
            product_code=product,
            revision=CONFIG.ethercat.revision,
            alias=0,
        )


class EtherCATInitializationTests(unittest.TestCase):
    def test_ready_bus_is_idempotent_and_performs_zero_writes(self) -> None:
        controller = FakeBusController(ready=True)

        report = ensure_ethercat_ready(controller, CONFIG.ethercat, CONFIG.axes)

        self.assertTrue(report.already_ready)
        self.assertEqual(controller.writes, [])

    def test_power_cycle_state_is_scanned_mapped_and_started_disabled(self) -> None:
        controller = FakeBusController()

        report = ensure_ethercat_ready(controller, CONFIG.ethercat, CONFIG.axes)

        self.assertFalse(report.already_ready)
        self.assertEqual(controller.phase, "ready")
        self.assertFalse(controller.master)
        self.assertEqual(controller.enabled, [False, False, False])
        self.assertEqual(controller.axis_address, [1, 2, 3])
        self.assertEqual(controller.axis_type, [65, 65, 65])
        self.assertEqual(controller.drive_profile, [30, 30, 30])
        self.assertEqual(
            controller.writes,
            [
                "stop:0",
                "scan:0",
                "map:0:1:65:30",
                "map:1:2:65:30",
                "map:2:3:65:30",
                "start:0",
            ],
        )

    def test_wrong_node_identity_never_maps_or_starts(self) -> None:
        controller = FakeBusController()
        controller.identity_ok = False

        with self.assertRaisesRegex(SafetyError, "节点身份"):
            ensure_ethercat_ready(controller, CONFIG.ethercat, CONFIG.axes)

        self.assertFalse(any(action.startswith("map:") for action in controller.writes))
        self.assertNotIn("start:0", controller.writes)

    def test_enabled_axis_or_wdog_refuses_before_bus_writes(self) -> None:
        for setup in ("wdog", "axis"):
            with self.subTest(setup=setup):
                controller = FakeBusController()
                if setup == "wdog":
                    controller.master = True
                else:
                    controller.enabled[1] = True

                with self.assertRaisesRegex(SafetyError, "拒绝自动初始化"):
                    ensure_ethercat_ready(controller, CONFIG.ethercat, CONFIG.axes)

                self.assertEqual(controller.writes, [])

    def test_scan_count_timeout_never_maps_or_starts(self) -> None:
        controller = FakeBusController()
        controller.scan_count = 1
        fast = replace(
            CONFIG.ethercat,
            scan_timeout_seconds=0.01,
            poll_interval_seconds=0.01,
        )

        with self.assertRaisesRegex(SafetyError, "扫描超时"):
            ensure_ethercat_ready(controller, fast, CONFIG.axes)

        self.assertEqual(controller.writes.count("scan:0"), 1)
        self.assertFalse(any(action.startswith("map:") for action in controller.writes))
        self.assertNotIn("start:0", controller.writes)

    def test_failure_reports_the_exact_initialization_phase(self) -> None:
        controller = FakeBusController()

        def fail_stop(_slot: int = 0) -> str:
            raise RuntimeError("simulated unsupported command")

        controller.stop_bus = fail_stop  # type: ignore[method-assign]

        with self.assertRaisesRegex(SafetyError, "停止总线.*simulated unsupported command"):
            ensure_ethercat_ready(controller, CONFIG.ethercat, CONFIG.axes)


if __name__ == "__main__":
    unittest.main()
