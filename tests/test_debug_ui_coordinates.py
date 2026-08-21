from __future__ import annotations

import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import MagicMock, PropertyMock, patch

from lpmc.coordinates import (
    PHASE_MOTION_IN_PROGRESS,
    PHASE_STABLE,
    AxisCoordinate,
    CoordinateCheckpoint,
)
from lpmc.debug_ui import SafeJogUI
from lpmc.models import AxisState, ControllerInfo


CONTROLLER_INFO = ControllerInfo("ECI3428", "20170813", "260503606")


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


def checkpoint(
    *,
    phase: str = PHASE_STABLE,
    sequence: int = 1,
) -> CoordinateCheckpoint:
    positions = (100.0, -200.0, 400.0)
    scales = (2000.0, 2000.0, 4000.0)
    names = ("X", "Y", "Z")
    return CoordinateCheckpoint(
        schema_version=1,
        sequence=sequence,
        saved_at_utc="2026-07-29T12:00:00.000+00:00",
        controller_model=CONTROLLER_INFO.model,
        controller_id=CONTROLLER_INFO.controller_id,
        phase=phase,
        reason="test checkpoint",
        origin_defined=True,
        axes=tuple(
            AxisCoordinate(
                axis=axis,
                name=names[axis],
                counts_per_mm=scales[axis],
                command_position=positions[axis],
                feedback_position=positions[axis],
                drive_actual_position=round(positions[axis]),
            )
            for axis in range(3)
        ),
    )


class DebugUICoordinateTests(unittest.TestCase):
    def setUp(self) -> None:
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display is unavailable: {exc}")
        self.root.withdraw()
        self.temporary = tempfile.TemporaryDirectory()
        state_path = Path(self.temporary.name) / "coordinate_state.json"
        self.path_patch = patch(
            "lpmc.debug_ui.COORDINATE_STATE_PATH",
            state_path,
        )
        self.path_patch.start()
        self.ui = SafeJogUI(self.root)
        self.ui.controller_info = CONTROLLER_INFO

    def tearDown(self) -> None:
        if hasattr(self, "ui"):
            self.ui.controller.close()
        if hasattr(self, "path_patch"):
            self.path_patch.stop()
        if hasattr(self, "temporary"):
            self.temporary.cleanup()
        if hasattr(self, "root"):
            self.root.destroy()

    def test_stable_matching_checkpoint_enables_ordinary_debug_jog(self) -> None:
        saved = checkpoint()
        states = tuple(
            axis_state(axis, value)
            for axis, value in enumerate((100.0, -200.0, 400.0))
        )
        store = MagicMock()
        store.load.return_value = saved
        self.ui.coordinate_store = store

        with patch(
            "lpmc.debug_ui.capture_stable_coordinates",
            return_value=(states, {0: 100, 1: -200, 2: 400}),
        ):
            self.ui._initialize_coordinate_guard()

        self.assertTrue(self.ui.coordinate_journal_ready)
        self.assertEqual(str(self.ui.positive_button["state"]), "normal")
        self.assertEqual(str(self.ui.negative_button["state"]), "normal")

    def test_dirty_checkpoint_blocks_ordinary_jog_but_keeps_e952_escape(self) -> None:
        dirty = checkpoint(phase=PHASE_MOTION_IN_PROGRESS)
        states = tuple(
            axis_state(axis, value)
            for axis, value in enumerate((100.0, -200.0, 400.0))
        )
        store = MagicMock()
        store.load.return_value = dirty
        self.ui.coordinate_store = store

        with patch(
            "lpmc.debug_ui.capture_stable_coordinates",
            return_value=(states, {0: 100, 1: -200, 2: 400}),
        ):
            self.ui._initialize_coordinate_guard()

        self.assertFalse(self.ui.coordinate_journal_ready)
        self.assertEqual(str(self.ui.positive_button["state"]), "disabled")
        self.assertEqual(str(self.ui.negative_button["state"]), "disabled")

        axis2 = next(
            label
            for label, axis in self.ui.axis_selections.items()
            if axis == 2
        )
        self.ui.axis.set(axis2)
        self.ui._axis_selected()
        self.ui.e952_escape.set(True)
        self.ui._toggle_e952_escape()

        self.assertEqual(str(self.ui.positive_button["state"]), "normal")
        self.assertEqual(str(self.ui.negative_button["state"]), "disabled")

    def test_e952_escape_marks_shared_motion_before_task_start(self) -> None:
        dirty = checkpoint(phase=PHASE_MOTION_IN_PROGRESS)
        marked = checkpoint(
            phase=PHASE_MOTION_IN_PROGRESS,
            sequence=2,
        )
        store = MagicMock()
        store.load.return_value = dirty
        store.mark_motion_started.return_value = marked
        self.ui.coordinate_store = store
        self.ui.coordinate_checkpoint = dirty
        self.ui.coordinate_journal_ready = False
        self.ui.armed.set(True)
        axis2 = next(
            label
            for label, axis in self.ui.axis_selections.items()
            if axis == 2
        )
        self.ui.axis.set(axis2)
        self.ui._axis_selected()
        self.ui.e952_escape.set(True)
        self.ui._toggle_e952_escape()
        task = MagicMock()

        with (
            patch.object(
                type(self.ui.controller),
                "connected",
                new_callable=PropertyMock,
                return_value=True,
            ),
            patch("lpmc.debug_ui.messagebox.askyesno", return_value=True),
            patch("lpmc.debug_ui.GuardedJogTask", return_value=task),
        ):
            self.ui._start_jog(1)

        store.mark_motion_started.assert_called_once()
        self.assertIn("debug jog axis 2", store.mark_motion_started.call_args.args[0])
        task.start.assert_called_once()
        self.assertTrue(self.ui._coordinate_motion_marked)

    def test_finished_consistent_debug_jog_saves_shared_stable_checkpoint(
        self,
    ) -> None:
        dirty = checkpoint(phase=PHASE_MOTION_IN_PROGRESS)
        saved = checkpoint(sequence=2)
        states = tuple(
            axis_state(axis, value)
            for axis, value in enumerate((110.0, -200.0, 400.0))
        )
        store = MagicMock()
        store.save_stable.return_value = saved
        self.ui.coordinate_store = store
        self.ui.coordinate_checkpoint = dirty
        self.ui._coordinate_motion_marked = True

        with (
            patch.object(
                type(self.ui.controller),
                "connected",
                new_callable=PropertyMock,
                return_value=True,
            ),
            patch(
                "lpmc.debug_ui.capture_stable_coordinates",
                return_value=(states, {0: 110, 1: -200, 2: 400}),
            ),
        ):
            self.ui._recover_coordinate_journal_after_debug_task(
                "debug jog finished safely"
            )

        store.save_stable.assert_called_once_with(
            controller_info=CONTROLLER_INFO,
            states=states,
            axis_configs=self.ui.config.axis_config,
            drive_actual_positions={0: 110, 1: -200, 2: 400},
            origin_defined=True,
            reason="debug jog finished safely",
        )
        self.assertTrue(self.ui.coordinate_journal_ready)
        self.assertIs(self.ui.coordinate_checkpoint, saved)

    def test_finished_offset_mismatch_keeps_motion_marker(self) -> None:
        dirty = checkpoint(phase=PHASE_MOTION_IN_PROGRESS)
        states = tuple(
            axis_state(axis, value)
            for axis, value in enumerate((100.0, -200.0, 119986.0))
        )
        store = MagicMock()
        self.ui.coordinate_store = store
        self.ui.coordinate_checkpoint = dirty
        self.ui._coordinate_motion_marked = True

        with (
            patch.object(
                type(self.ui.controller),
                "connected",
                new_callable=PropertyMock,
                return_value=True,
            ),
            patch(
                "lpmc.debug_ui.capture_stable_coordinates",
                return_value=(states, {0: 100, 1: -200, 2: 0}),
            ),
        ):
            self.ui._recover_coordinate_journal_after_debug_task(
                "debug jog finished safely"
            )

        store.save_stable.assert_not_called()
        self.assertFalse(self.ui.coordinate_journal_ready)
        self.assertIn("偏移不连续", self.ui.coordinate_guard_status.get())


if __name__ == "__main__":
    unittest.main()
