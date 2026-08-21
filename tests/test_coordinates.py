from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from lpmc.config import AxisConfig
from lpmc.coordinates import (
    PHASE_MOTION_IN_PROGRESS,
    CoordinateCheckpointStore,
    build_coordinate_offset_repair_plan,
    capture_stable_coordinates,
    checkpoint_compatibility_errors,
    checkpoint_matches_states,
    interrupted_motion_continuity_errors,
)
from lpmc.models import (
    AxisState,
    BusNodeState,
    ControllerInfo,
    DriveNodeState,
)


def axis_state(
    axis: int,
    position: float,
    feedback_position: float | None = None,
) -> AxisState:
    return AxisState(
        axis=axis,
        axis_type=65,
        axis_address=axis + 1,
        enabled=False,
        idle=True,
        command_position=position,
        feedback_position=(
            position if feedback_position is None else feedback_position
        ),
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

    def test_interrupted_motion_continuity_uses_constant_drive_offsets(self) -> None:
        info = ControllerInfo("ECI3428", "20170813", "260503606")
        configs = axis_configs()
        saved_states = tuple(
            axis_state(axis, value)
            for axis, value in enumerate((100.0, -200.0, -199975.0))
        )
        saved_drive_positions = {0: 100, 1: -200, 2: -79979}
        current_states = tuple(
            axis_state(axis, value)
            for axis, value in enumerate((100.0, -200.0, -260728.0))
        )
        current_drive_positions = {0: 100, 1: -200, 2: -140732}
        with tempfile.TemporaryDirectory() as directory:
            store = CoordinateCheckpointStore(
                Path(directory) / "coordinate_state.json"
            )
            store.save_stable(
                controller_info=info,
                states=saved_states,
                axis_configs=configs,
                drive_actual_positions=saved_drive_positions,
                origin_defined=True,
                reason="before interrupted motion",
            )
            checkpoint = store.mark_motion_started("axis 2 move")

            errors = interrupted_motion_continuity_errors(
                checkpoint,
                current_states,
                current_drive_positions,
            )
            bad_errors = interrupted_motion_continuity_errors(
                checkpoint,
                current_states,
                {**current_drive_positions, 2: -140700},
            )
            missing_errors = interrupted_motion_continuity_errors(
                checkpoint,
                current_states,
                {0: 100, 1: -200},
            )

        self.assertEqual(errors, ())
        self.assertIn("MPOS/drive offset changed", " ".join(bad_errors))
        self.assertIn(
            "current drive actual position is unavailable",
            " ".join(missing_errors),
        )

    def test_offset_repair_preserves_debug_motion_and_only_writes_reset_axis(
        self,
    ) -> None:
        info = ControllerInfo("ECI3428", "20170813", "260503606")
        configs = axis_configs()
        saved_states = (
            axis_state(0, 14.0),
            axis_state(1, 7855.0, 7856.0),
            axis_state(2, -1.0),
        )
        saved_drive_positions = {0: 14, 1: 7856, 2: 119986}
        current_states = (
            axis_state(0, 14.0),
            axis_state(1, -49998.0),
            axis_state(2, 119986.0),
        )
        current_drive_positions = {0: 14, 1: -49996, 2: 119986}
        with tempfile.TemporaryDirectory() as directory:
            store = CoordinateCheckpointStore(
                Path(directory) / "coordinate_state.json"
            )
            store.save_stable(
                controller_info=info,
                states=saved_states,
                axis_configs=configs,
                drive_actual_positions=saved_drive_positions,
                origin_defined=True,
                reason="before failed torque task",
            )
            checkpoint = store.mark_motion_started("constant torque task axis 1")

            plan = build_coordinate_offset_repair_plan(
                checkpoint,
                current_states,
                current_drive_positions,
            )

        by_axis = {item.axis: item for item in plan}
        self.assertFalse(by_axis[0].requires_write)
        self.assertFalse(by_axis[1].requires_write)
        self.assertEqual(by_axis[1].target_command_position, -49997.0)
        self.assertEqual(by_axis[1].target_feedback_position, -49996.0)
        self.assertTrue(by_axis[2].requires_write)
        self.assertEqual(by_axis[2].saved_command_offset, -119987.0)
        self.assertEqual(by_axis[2].target_command_position, -1.0)
        self.assertEqual(by_axis[2].target_feedback_position, -1.0)
        self.assertEqual(by_axis[2].command_adjustment, -119987.0)


if __name__ == "__main__":
    unittest.main()
