from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from lpmc.config import AxisConfig
from lpmc.coordinates import (
    PHASE_MOTION_IN_PROGRESS,
    CoordinateCheckpointStore,
    capture_stable_coordinates,
    checkpoint_compatibility_errors,
    checkpoint_matches_states,
)
from lpmc.models import (
    AxisState,
    BusNodeState,
    ControllerInfo,
    DriveNodeState,
)


def axis_state(axis: int, position: float) -> AxisState:
    return AxisState(
        axis=axis,
        axis_type=65,
        axis_address=axis + 1,
        enabled=False,
        idle=True,
        command_position=position,
        feedback_position=position,
        feedback_speed=0.0,
        status_word=0,
        drive_profile=30,
        torque=None,
    )


def axis_configs() -> dict[int, AxisConfig]:
    return {
        0: AxisConfig(0, "X", "X+", True, 1.27, 1.0, 2000.0, 10000.0),
        1: AxisConfig(1, "Y", "Y+", True, 1.27, 1.0, 2000.0, 10000.0),
        2: AxisConfig(2, "Z", "Z+", True, 1.27, 1.0, 4000.0, 10000.0),
    }


class FakeCoordinateController:
    def __init__(self) -> None:
        self.positions = {0: 100.0, 1: -200.0, 2: 400.0}
        self.master = False

    def master_enabled(self) -> bool:
        return self.master

    def read_axes(self, axes: tuple[int, ...]) -> list[AxisState]:
        return [axis_state(axis, self.positions[axis]) for axis in axes]

    def read_drive_nodes(
        self, axes: tuple[int, ...]
    ) -> list[DriveNodeState]:
        return [
            DriveNodeState(
                slot=0,
                node=axis,
                bus_node=BusNodeState(
                    slot=0,
                    node=axis,
                    raw_status=1,
                    exists=True,
                    communication_error=False,
                    node_error=False,
                ),
                status_word=0x1650,
                standard_error_code=0,
                mode_display=8,
                manufacturer_fault_code=0,
                actual_position=round(self.positions[axis]),
            )
            for axis in axes
        ]


class CoordinatePersistenceTests(unittest.TestCase):
    def test_stable_capture_uses_xyz_axis_scales_and_drive_positions(self) -> None:
        controller = FakeCoordinateController()

        states, drive_positions = capture_stable_coordinates(
            controller,  # type: ignore[arg-type]
            (0, 1, 2),
            samples=2,
            sample_interval_seconds=0.01,
        )

        self.assertEqual([state.feedback_position for state in states], [100, -200, 400])
        self.assertEqual(drive_positions, {0: 100, 1: -200, 2: 400})

    def test_atomic_journal_marks_motion_and_falls_back_to_backup(self) -> None:
        info = ControllerInfo("ECI3428", "20170813", "260503606")
        configs = axis_configs()
        states = tuple(axis_state(axis, value) for axis, value in enumerate((10, 20, 30)))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "coordinate_state.json"
            store = CoordinateCheckpointStore(path)
            first = store.save_stable(
                controller_info=info,
                states=states,
                axis_configs=configs,
                drive_actual_positions={0: 10, 1: 20, 2: 30},
                origin_defined=True,
                reason="origin",
            )
            dirty = store.mark_motion_started("axis 0 move")
            self.assertEqual(dirty.phase, PHASE_MOTION_IN_PROGRESS)
            self.assertGreater(dirty.sequence, first.sequence)

            restored = store.save_stable(
                controller_info=info,
                states=states,
                axis_configs=configs,
                drive_actual_positions={0: 10, 1: 20, 2: 30},
                origin_defined=True,
                reason="finished",
            )
            self.assertTrue(restored.stable)
            self.assertTrue(restored.origin_defined)
            path.write_text("{corrupt", encoding="utf-8")

            fallback = CoordinateCheckpointStore(path).load()

            self.assertIsNotNone(fallback)
            self.assertEqual(fallback.phase, PHASE_MOTION_IN_PROGRESS)

    def test_motion_marker_forbids_stable_backup_after_primary_corruption(self) -> None:
        info = ControllerInfo("ECI3428", "20170813", "260503606")
        configs = axis_configs()
        states = tuple(axis_state(axis, value) for axis, value in enumerate((10, 20, 30)))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "coordinate_state.json"
            store = CoordinateCheckpointStore(path)
            store.save_stable(
                controller_info=info,
                states=states,
                axis_configs=configs,
                drive_actual_positions={0: 10, 1: 20, 2: 30},
                origin_defined=True,
                reason="stable",
            )
            store.mark_motion_started("motion")
            path.write_text("{corrupt", encoding="utf-8")

            fallback = CoordinateCheckpointStore(path).load()

            self.assertIsNotNone(fallback)
            assert fallback is not None
            self.assertEqual(fallback.phase, PHASE_MOTION_IN_PROGRESS)

    def test_identity_scale_and_coordinate_matching_gate_restore(self) -> None:
        info = ControllerInfo("ECI3428", "20170813", "260503606")
        configs = axis_configs()
        states = tuple(axis_state(axis, value) for axis, value in enumerate((10, 20, 30)))
        with tempfile.TemporaryDirectory() as directory:
            store = CoordinateCheckpointStore(
                Path(directory) / "coordinate_state.json"
            )
            checkpoint = store.save_stable(
                controller_info=info,
                states=states,
                axis_configs=configs,
                drive_actual_positions={0: 10, 1: 20, 2: 30},
                origin_defined=True,
                reason="stable",
            )

            self.assertFalse(
                checkpoint_compatibility_errors(checkpoint, info, configs)
            )
            self.assertTrue(checkpoint_matches_states(checkpoint, states))
            wrong_info = ControllerInfo("ECI3428", "20170813", "other")
            self.assertIn(
                "controller ID",
                " ".join(
                    checkpoint_compatibility_errors(
                        checkpoint, wrong_info, configs
                    )
                ),
            )
            wrong_scale = dict(configs)
            wrong_scale[2] = AxisConfig(
                2, "Z", "Z+", True, 1.27, 1.0, 2000.0, 10000.0
            )
            self.assertIn(
                "counts_per_mm",
                " ".join(
                    checkpoint_compatibility_errors(
                        checkpoint, info, wrong_scale
                    )
                ),
            )


if __name__ == "__main__":
    unittest.main()
