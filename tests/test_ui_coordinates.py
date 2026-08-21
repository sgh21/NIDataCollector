from __future__ import annotations

import tempfile
import tkinter as tk
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, patch

from lpmc.coordinates import (
    PHASE_MOTION_IN_PROGRESS,
    PHASE_STABLE,
    AxisCoordinate,
    CoordinateCheckpoint,
)
from lpmc.errors import SafetyError
from lpmc.models import AxisState, ControllerInfo
from lpmc.ui import MotionControlUI


CONTROLLER_INFO = ControllerInfo("ECI3428", "20170813", "260503606")


def coordinate_state(axis: int, position: float) -> AxisState:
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


def stable_checkpoint(
    positions: tuple[float, float, float] = (100.0, 200.0, 400.0),
    *,
    sequence: int = 1,
    phase: str = PHASE_STABLE,
) -> CoordinateCheckpoint:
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


class CoordinateUITests(unittest.TestCase):
    def setUp(self) -> None:
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display is unavailable: {exc}")
        self.root.withdraw()
        self.temporary = tempfile.TemporaryDirectory()
        state_path = Path(self.temporary.name) / "coordinate_state.json"
        self.path_patch = patch("lpmc.ui.COORDINATE_STATE_PATH", state_path)
        self.path_patch.start()
        self.ui = MotionControlUI(self.root)

    def tearDown(self) -> None:
        if hasattr(self, "ui"):
            self.ui._stop_sampler()
            self.ui.controller.close()
        if hasattr(self, "path_patch"):
            self.path_patch.stop()
        if hasattr(self, "temporary"):
            self.temporary.cleanup()
        if hasattr(self, "root"):
            self.root.destroy()

    def test_origin_controls_start_disabled_and_z_uses_4000_counts_per_mm(self) -> None:
        self.assertEqual(self.ui.config.axis_config[0].counts_per_mm, 2000.0)
        self.assertEqual(self.ui.config.axis_config[1].counts_per_mm, 2000.0)
        self.assertEqual(self.ui.config.axis_config[2].counts_per_mm, 4000.0)
        self.assertEqual(str(self.ui.coordinate_set_origin_button["state"]), "disabled")
        self.assertEqual(str(self.ui.coordinate_restore_button["state"]), "disabled")
        self.assertEqual(str(self.ui.coordinate_adopt_button["state"]), "disabled")
        self.assertEqual(
            str(self.ui.coordinate_offset_repair_button["state"]),
            "disabled",
        )
        self.assertEqual(str(self.ui.coordinate_return_button["state"]), "disabled")

    def test_stable_checkpoint_retry_waits_for_transient_settling(self) -> None:
        stable = SimpleNamespace(phase=PHASE_STABLE, sequence=12)
        with (
            patch.object(
                self.ui,
                "_save_stable_coordinate_checkpoint",
                side_effect=[SafetyError("MPOS is still settling"), stable],
            ) as save,
            patch("lpmc.ui.time.sleep") as sleep,
        ):
            result = self.ui._save_stable_coordinate_checkpoint_with_retry(
                "position task finished safely",
                attempts=3,
                retry_delay_seconds=0.2,
            )

        self.assertIs(result, stable)
        self.assertEqual(save.call_count, 2)
        sleep.assert_called_once_with(0.2)

    def test_next_motion_reconciles_dirty_checkpoint_in_same_session(self) -> None:
        dirty = SimpleNamespace(phase=PHASE_MOTION_IN_PROGRESS, sequence=7)
        stable = SimpleNamespace(phase=PHASE_STABLE, sequence=8)
        next_dirty = SimpleNamespace(phase=PHASE_MOTION_IN_PROGRESS, sequence=9)
        store = MagicMock()
        store.mark_motion_started.return_value = next_dirty
        self.ui.coordinate_store = store
        self.ui.coordinate_checkpoint = dirty
        self.ui.coordinate_session_ready = True

        with (
            patch.object(
                self.ui,
                "_save_stable_coordinate_checkpoint_with_retry",
                return_value=stable,
            ) as reconcile,
            patch.object(self.ui, "_log") as log,
        ):
            self.ui._mark_coordinate_motion_started("new relative move")

        reconcile.assert_called_once_with(
            "pre-motion reconciliation after completed task"
        )
        store.mark_motion_started.assert_called_once_with("new relative move")
        self.assertIs(self.ui.coordinate_checkpoint, next_dirty)
        self.assertIn("重新确认三轴稳定", log.call_args.args[0])

    def test_reconnected_dirty_checkpoint_is_never_auto_reconciled(self) -> None:
        self.ui.coordinate_checkpoint = SimpleNamespace(
            phase=PHASE_MOTION_IN_PROGRESS,
            sequence=7,
        )
        self.ui.coordinate_session_ready = False

        with (
            patch.object(
                self.ui,
                "_save_stable_coordinate_checkpoint_with_retry",
            ) as reconcile,
            self.assertRaisesRegex(SafetyError, "当前坐标尚未确认"),
        ):
            self.ui._mark_coordinate_motion_started("must remain blocked")

        reconcile.assert_not_called()

    def test_idle_poll_reconciles_dirty_checkpoint_without_new_motion(self) -> None:
        self.ui.coordinate_checkpoint = SimpleNamespace(
            phase=PHASE_MOTION_IN_PROGRESS,
            sequence=7,
        )
        self.ui.coordinate_session_ready = True
        self.ui._next_coordinate_checkpoint = 0.0
        stable = SimpleNamespace(phase=PHASE_STABLE, sequence=8)

        with (
            patch.object(
                type(self.ui.controller),
                "connected",
                new_callable=PropertyMock,
                return_value=True,
            ),
            patch.object(
                self.ui,
                "_save_stable_coordinate_checkpoint_with_retry",
                return_value=stable,
            ) as reconcile,
            patch.object(self.ui, "_log") as log,
        ):
            self.ui._maybe_checkpoint_idle_coordinates(10.0)

        reconcile.assert_called_once_with(
            "idle reconciliation after completed task",
            attempts=1,
            retry_delay_seconds=0.0,
        )
        self.assertIn("自动修复检查点", log.call_args.args[0])

    def test_startup_mismatch_no_keeps_manual_restore_and_motion_locked(self) -> None:
        checkpoint = stable_checkpoint()
        states = tuple(coordinate_state(axis, 0.0) for axis in range(3))
        self.ui.coordinate_store = MagicMock()
        self.ui.coordinate_store.load.return_value = checkpoint

        with (
            patch(
                "lpmc.ui.capture_stable_coordinates",
                return_value=(states, {}),
            ),
            patch("lpmc.ui.messagebox.askyesno", return_value=False) as prompt,
            patch.object(
                self.ui,
                "_restore_coordinate_checkpoint_transaction",
            ) as restore,
        ):
            self.ui._initialize_coordinate_session(CONTROLLER_INFO)

        self.assertEqual(prompt.call_count, 1)
        prompt_text = prompt.call_args.args[1]
        self.assertIn("疑似重新上电", prompt_text)
        self.assertIn("超过 2 counts", prompt_text)
        self.assertIn("Z: DPOS 当前 0 / 保存 400 / Δ -400 counts", prompt_text)
        restore.assert_not_called()
        self.assertFalse(self.ui.coordinate_session_ready)
        self.assertIs(self.ui.coordinate_checkpoint, checkpoint)
        self.assertIn("手动恢复选项已保留", self.ui.coordinate_status.get())

    def test_startup_mismatch_yes_restores_without_second_confirmation(self) -> None:
        checkpoint = stable_checkpoint()
        restored = stable_checkpoint(sequence=2)
        states = tuple(coordinate_state(axis, 0.0) for axis in range(3))
        self.ui.coordinate_store = MagicMock()
        self.ui.coordinate_store.load.return_value = checkpoint

        with (
            patch(
                "lpmc.ui.capture_stable_coordinates",
                return_value=(states, {}),
            ),
            patch("lpmc.ui.messagebox.askyesno", return_value=True) as prompt,
            patch.object(
                self.ui,
                "_restore_coordinate_checkpoint_transaction",
                return_value=restored,
            ) as restore,
        ):
            self.ui._initialize_coordinate_session(CONTROLLER_INFO)

        self.assertEqual(prompt.call_count, 1)
        restore.assert_called_once_with(
            checkpoint,
            reason="operator accepted startup coordinate restore prompt",
        )
        self.assertTrue(self.ui.coordinate_session_ready)
        self.assertIs(self.ui.coordinate_checkpoint, restored)
        self.assertEqual(
            self.ui.operation_status.get(),
            "掉电前坐标已恢复（平台未运动）",
        )

    def test_startup_coordinates_within_two_counts_do_not_prompt(self) -> None:
        checkpoint = stable_checkpoint()
        states = tuple(
            coordinate_state(axis, position)
            for axis, position in enumerate((102.0, 198.0, 402.0))
        )
        self.ui.coordinate_store = MagicMock()
        self.ui.coordinate_store.load.return_value = checkpoint

        with (
            patch(
                "lpmc.ui.capture_stable_coordinates",
                return_value=(states, {}),
            ),
            patch("lpmc.ui.messagebox.askyesno") as prompt,
        ):
            self.ui._initialize_coordinate_session(CONTROLLER_INFO)

        prompt.assert_not_called()
        self.assertTrue(self.ui.coordinate_session_ready)

    def test_startup_motion_in_progress_warns_but_never_offers_restore(self) -> None:
        checkpoint = stable_checkpoint(phase=PHASE_MOTION_IN_PROGRESS)
        self.ui.coordinate_store = MagicMock()
        self.ui.coordinate_store.load.return_value = checkpoint

        with (
            patch("lpmc.ui.messagebox.showwarning") as warning,
            patch("lpmc.ui.messagebox.askyesno") as prompt,
        ):
            self.ui._initialize_coordinate_session(CONTROLLER_INFO)

        warning.assert_called_once()
        prompt.assert_not_called()
        self.assertFalse(self.ui.coordinate_session_ready)

    def test_startup_prompt_restore_failure_keeps_manual_option(self) -> None:
        checkpoint = stable_checkpoint()
        states = tuple(coordinate_state(axis, 0.0) for axis in range(3))
        self.ui.coordinate_store = MagicMock()
        self.ui.coordinate_store.load.return_value = checkpoint

        with (
            patch(
                "lpmc.ui.capture_stable_coordinates",
                return_value=(states, {}),
            ),
            patch("lpmc.ui.messagebox.askyesno", return_value=True),
            patch("lpmc.ui.messagebox.showerror") as error,
            patch.object(
                self.ui,
                "_restore_coordinate_checkpoint_transaction",
                side_effect=SafetyError("readback mismatch"),
            ),
        ):
            self.ui._initialize_coordinate_session(CONTROLLER_INFO)

        error.assert_called_once()
        self.assertFalse(self.ui.coordinate_session_ready)
        self.assertIs(self.ui.coordinate_checkpoint, checkpoint)
        self.assertIn("手动恢复选项已保留", self.ui.coordinate_status.get())

    def test_restore_transaction_rolls_back_if_readback_does_not_match(self) -> None:
        checkpoint = stable_checkpoint()
        before_states = tuple(coordinate_state(axis, 0.0) for axis in range(3))
        bad_readback = tuple(coordinate_state(axis, 0.0) for axis in range(3))
        self.ui.controller_info = CONTROLLER_INFO

        with (
            patch.object(self.ui, "_require_connected"),
            patch(
                "lpmc.ui.capture_stable_coordinates",
                side_effect=[(before_states, {}), (bad_readback, {})],
            ),
            patch.object(
                self.ui.controller,
                "set_axes_coordinates",
            ) as set_coordinates,
            patch("lpmc.ui.time.sleep"),
            self.assertRaisesRegex(SafetyError, "检查点不一致"),
        ):
            self.ui._restore_coordinate_checkpoint_transaction(
                checkpoint,
                reason="test restore",
            )

        self.assertEqual(set_coordinates.call_count, 2)
        rollback = set_coordinates.call_args_list[1].args[0]
        self.assertEqual(
            rollback,
            {axis: (0.0, 0.0) for axis in range(3)},
        )
        self.assertFalse(self.ui.coordinate_session_ready)

    def test_adopt_current_coordinates_preserves_origin_without_device_write(self) -> None:
        checkpoint = stable_checkpoint(
            positions=(100.0, -200.0, -199975.0),
            phase=PHASE_MOTION_IN_PROGRESS,
        )
        adopted = stable_checkpoint(
            positions=(100.0, -200.0, -260728.0),
            sequence=2,
        )
        states = tuple(
            coordinate_state(axis, value)
            for axis, value in enumerate((100.0, -200.0, -260728.0))
        )
        drive_positions = {0: 100, 1: -200, 2: -260728}
        store = MagicMock()
        store.load.return_value = checkpoint
        store.save_stable.return_value = adopted
        self.ui.coordinate_store = store
        self.ui.coordinate_checkpoint = checkpoint
        self.ui.controller_info = CONTROLLER_INFO
        self.ui.position_armed.set(True)

        with (
            patch.object(self.ui, "_require_connected"),
            patch(
                "lpmc.ui.capture_stable_coordinates",
                side_effect=[
                    (states, drive_positions),
                    (states, drive_positions),
                ],
            ),
            patch("lpmc.ui.messagebox.askyesno", return_value=True) as prompt,
            patch.object(
                self.ui.controller,
                "set_axes_coordinates",
            ) as set_coordinates,
            patch.object(self.ui, "_refresh_axes"),
        ):
            self.ui._adopt_current_coordinates_after_interrupted_motion()

        set_coordinates.assert_not_called()
        self.assertEqual(prompt.call_count, 1)
        self.assertIn("不写控制器坐标", prompt.call_args.args[1])
        store.save_stable.assert_called_once_with(
            controller_info=CONTROLLER_INFO,
            states=states,
            axis_configs=self.ui.config.axis_config,
            drive_actual_positions=drive_positions,
            origin_defined=True,
            reason="operator adopted current coordinates after interrupted motion",
        )
        self.assertTrue(self.ui.coordinate_session_ready)
        self.assertIs(self.ui.coordinate_checkpoint, adopted)
        self.assertIn("未移动、未清零", self.ui.coordinate_status.get())

    def test_adopt_current_coordinates_rejects_drive_offset_discontinuity(self) -> None:
        checkpoint = stable_checkpoint(
            positions=(100.0, -200.0, -199975.0),
            phase=PHASE_MOTION_IN_PROGRESS,
        )
        states = tuple(
            coordinate_state(axis, value)
            for axis, value in enumerate((100.0, -200.0, -260728.0))
        )
        store = MagicMock()
        store.load.return_value = checkpoint
        self.ui.coordinate_store = store
        self.ui.coordinate_checkpoint = checkpoint
        self.ui.controller_info = CONTROLLER_INFO
        self.ui.position_armed.set(True)

        with (
            patch.object(self.ui, "_require_connected"),
            patch(
                "lpmc.ui.capture_stable_coordinates",
                return_value=(states, {0: 100, 1: -200, 2: -260700}),
            ),
            patch("lpmc.ui.messagebox.askyesno") as prompt,
            patch.object(self.ui, "_report_error") as report,
        ):
            self.ui._adopt_current_coordinates_after_interrupted_motion()

        prompt.assert_not_called()
        store.save_stable.assert_not_called()
        report.assert_called_once()
        self.assertIn("位置连续性检查失败", str(report.call_args.args[1]))
        self.assertFalse(self.ui.coordinate_session_ready)

    def test_adopt_current_coordinates_rejects_change_during_confirmation(self) -> None:
        checkpoint = stable_checkpoint(
            positions=(100.0, -200.0, -199975.0),
            phase=PHASE_MOTION_IN_PROGRESS,
        )
        states = tuple(
            coordinate_state(axis, value)
            for axis, value in enumerate((100.0, -200.0, -260728.0))
        )
        shifted_states = tuple(
            coordinate_state(axis, value)
            for axis, value in enumerate((100.0, -200.0, -260720.0))
        )
        store = MagicMock()
        store.load.return_value = checkpoint
        self.ui.coordinate_store = store
        self.ui.coordinate_checkpoint = checkpoint
        self.ui.controller_info = CONTROLLER_INFO
        self.ui.position_armed.set(True)

        with (
            patch.object(self.ui, "_require_connected"),
            patch(
                "lpmc.ui.capture_stable_coordinates",
                side_effect=[
                    (states, {0: 100, 1: -200, 2: -260728}),
                    (shifted_states, {0: 100, 1: -200, 2: -260720}),
                ],
            ),
            patch("lpmc.ui.messagebox.askyesno", return_value=True),
            patch.object(self.ui, "_report_error") as report,
        ):
            self.ui._adopt_current_coordinates_after_interrupted_motion()

        store.save_stable.assert_not_called()
        report.assert_called_once()
        self.assertIn("确认期间轴 2 坐标发生变化", str(report.call_args.args[1]))
        self.assertFalse(self.ui.coordinate_session_ready)

    def test_adopt_button_only_enables_for_reconnected_dirty_checkpoint(self) -> None:
        self.ui.coordinate_checkpoint = stable_checkpoint(
            phase=PHASE_MOTION_IN_PROGRESS
        )
        self.ui.coordinate_session_ready = False

        with patch.object(
            type(self.ui.controller),
            "connected",
            new_callable=PropertyMock,
            return_value=True,
        ):
            self.ui._update_task_controls()

        self.assertEqual(str(self.ui.coordinate_adopt_button["state"]), "normal")
        self.assertEqual(
            str(self.ui.coordinate_offset_repair_button["state"]),
            "disabled",
        )

        self.ui.coordinate_offset_repair_confirmed.set(True)
        with patch.object(
            type(self.ui.controller),
            "connected",
            new_callable=PropertyMock,
            return_value=True,
        ):
            self.ui._update_task_controls()

        self.assertEqual(
            str(self.ui.coordinate_offset_repair_button["state"]),
            "normal",
        )

    def test_restore_work_offset_preserves_debug_motion_and_repairs_only_z(
        self,
    ) -> None:
        base = stable_checkpoint(
            positions=(14.0, 7855.0, -1.0),
            phase=PHASE_MOTION_IN_PROGRESS,
        )
        checkpoint = replace(
            base,
            axes=(
                replace(base.axes[0], drive_actual_position=14),
                replace(
                    base.axes[1],
                    feedback_position=7856.0,
                    drive_actual_position=7856,
                ),
                replace(base.axes[2], drive_actual_position=119986),
            ),
        )
        current_states = (
            coordinate_state(0, 14.0),
            coordinate_state(1, -49998.0),
            coordinate_state(2, 119986.0),
        )
        repaired_states = (
            coordinate_state(0, 14.0),
            coordinate_state(1, -49998.0),
            coordinate_state(2, -1.0),
        )
        drive_positions = {0: 14, 1: -49996, 2: 119986}
        repaired_checkpoint = stable_checkpoint(
            positions=(14.0, -49998.0, -1.0),
            sequence=2,
        )
        store = MagicMock()
        store.load.return_value = checkpoint
        store.save_stable.return_value = repaired_checkpoint
        self.ui.coordinate_store = store
        self.ui.coordinate_checkpoint = checkpoint
        self.ui.controller_info = CONTROLLER_INFO
        self.ui.position_armed.set(True)
        self.ui.coordinate_offset_repair_confirmed.set(True)

        with (
            patch.object(self.ui, "_require_connected"),
            patch(
                "lpmc.ui.capture_stable_coordinates",
                side_effect=[
                    (current_states, drive_positions),
                    (current_states, drive_positions),
                    (repaired_states, drive_positions),
                ],
            ),
            patch("lpmc.ui.messagebox.askyesno", return_value=True) as prompt,
            patch.object(
                self.ui.controller,
                "set_axes_coordinates",
            ) as set_coordinates,
            patch("lpmc.ui.time.sleep"),
            patch.object(self.ui, "_refresh_axes"),
        ):
            self.ui._repair_work_coordinate_offsets_after_bus_reset()

        set_coordinates.assert_called_once_with(
            {2: (-1.0, -1.0)},
            verify_tolerance_counts=2.0,
        )
        self.assertIn("Y: 当前 DPOS/MPOS -49998/-49998", prompt.call_args.args[1])
        self.assertIn("无需写入", prompt.call_args.args[1])
        self.assertIn("Z: 当前 DPOS/MPOS 119986/119986", prompt.call_args.args[1])
        self.assertIn("将修复", prompt.call_args.args[1])
        store.save_stable.assert_called_once_with(
            controller_info=CONTROLLER_INFO,
            states=repaired_states,
            axis_configs=self.ui.config.axis_config,
            drive_actual_positions=drive_positions,
            origin_defined=True,
            reason=(
                "operator restored work-coordinate offsets after "
                "bus/controller coordinate reset"
            ),
        )
        self.assertTrue(self.ui.coordinate_session_ready)
        self.assertIs(self.ui.coordinate_checkpoint, repaired_checkpoint)
        self.assertIn("修复轴：Z", self.ui.coordinate_status.get())

    def test_restore_work_offset_requires_explicit_no_power_cycle_confirmation(
        self,
    ) -> None:
        self.ui.coordinate_checkpoint = stable_checkpoint(
            phase=PHASE_MOTION_IN_PROGRESS
        )
        self.ui.controller_info = CONTROLLER_INFO
        self.ui.position_armed.set(True)

        with (
            patch.object(self.ui, "_require_connected"),
            patch("lpmc.ui.capture_stable_coordinates") as capture,
            patch.object(self.ui, "_report_error") as report,
        ):
            self.ui._repair_work_coordinate_offsets_after_bus_reset()

        capture.assert_not_called()
        report.assert_called_once()
        self.assertIn("均未断电或重启", str(report.call_args.args[1]))
        self.assertFalse(self.ui.coordinate_session_ready)

    def test_restore_work_offset_rolls_back_when_post_write_check_fails(
        self,
    ) -> None:
        base = stable_checkpoint(
            positions=(0.0, 0.0, -1.0),
            phase=PHASE_MOTION_IN_PROGRESS,
        )
        checkpoint = replace(
            base,
            axes=(
                base.axes[0],
                base.axes[1],
                replace(base.axes[2], drive_actual_position=119986),
            ),
        )
        current_states = (
            coordinate_state(0, 0.0),
            coordinate_state(1, 0.0),
            coordinate_state(2, 119986.0),
        )
        drive_positions = {0: 0, 1: 0, 2: 119986}
        store = MagicMock()
        store.load.return_value = checkpoint
        self.ui.coordinate_store = store
        self.ui.coordinate_checkpoint = checkpoint
        self.ui.controller_info = CONTROLLER_INFO
        self.ui.position_armed.set(True)
        self.ui.coordinate_offset_repair_confirmed.set(True)

        with (
            patch.object(self.ui, "_require_connected"),
            patch(
                "lpmc.ui.capture_stable_coordinates",
                side_effect=[
                    (current_states, drive_positions),
                    (current_states, drive_positions),
                    (current_states, drive_positions),
                ],
            ),
            patch("lpmc.ui.messagebox.askyesno", return_value=True),
            patch.object(
                self.ui.controller,
                "set_axes_coordinates",
            ) as set_coordinates,
            patch("lpmc.ui.time.sleep"),
            patch.object(self.ui, "_report_error") as report,
        ):
            self.ui._repair_work_coordinate_offsets_after_bus_reset()

        self.assertEqual(set_coordinates.call_count, 2)
        self.assertEqual(
            set_coordinates.call_args_list[0].args[0],
            {2: (-1.0, -1.0)},
        )
        self.assertEqual(
            set_coordinates.call_args_list[1].args[0],
            {2: (119986.0, 119986.0)},
        )
        store.save_stable.assert_not_called()
        report.assert_called_once()
        self.assertIn("回读仍不连续", str(report.call_args.args[1]))
        self.assertFalse(self.ui.coordinate_session_ready)


if __name__ == "__main__":
    unittest.main()
