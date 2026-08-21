from __future__ import annotations

import hashlib
import json
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from queue import Empty, SimpleQueue
from tkinter import messagebox, ttk

from .commissioning import (
    GuardedJogResult,
    GuardedJogTask,
    JogRequest,
    JogSample,
    MAX_COMMISSIONING_ACCELERATION,
    MAX_COMMISSIONING_DISTANCE,
    MAX_COMMISSIONING_HOLD_SECONDS,
    MAX_COMMISSIONING_SPEED,
    MAX_COMMISSIONING_TORQUE_PER_MILLE,
    MAX_E952_ESCAPE_ACCELERATION,
    MAX_E952_ESCAPE_DISTANCE,
    MAX_E952_ESCAPE_HOLD_SECONDS,
    MAX_E952_ESCAPE_SPEED,
    MAX_E952_ESCAPE_TORQUE_PER_MILLE,
    force_safe_stop,
)
from .config import MachineConfig
from .controller import ZMotionController
from .coordinates import (
    PHASE_STABLE,
    CoordinateCheckpoint,
    CoordinateCheckpointStore,
    capture_stable_coordinates,
    checkpoint_compatibility_errors,
    checkpoint_matches_states,
    coordinate_offset_continuity_errors,
)
from .ethercat import ensure_ethercat_ready
from .conversion import counts_to_mm
from .errors import SafetyError
from .models import AxisState, DriveNodeState


ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / "config" / "machine.toml"
COMMISSIONING_BACKUP_DIR = ROOT / "backups" / "commissioning"
COORDINATE_STATE_PATH = ROOT / "backups" / "runtime" / "coordinate_state.json"
COORDINATE_TOLERANCE_COUNTS = 2.0


class SafeJogUI:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.config = MachineConfig.load(CONFIG_PATH)
        self.controller = ZMotionController()
        self.coordinate_store = CoordinateCheckpointStore(COORDINATE_STATE_PATH)
        self.coordinate_checkpoint: CoordinateCheckpoint | None = None
        self.controller_info = None
        self.coordinate_journal_ready = False
        self.coordinate_gate_reason = "尚未连接并核对共享坐标检查点"
        self._coordinate_motion_marked = False
        self.ethercat_reinitialized_on_connect = False
        self.events: SimpleQueue[tuple[str, object]] = SimpleQueue()
        self.task: GuardedJogTask | None = None
        self._last_refresh = 0.0
        self.axis_selections = {
            self.config.axis_config[axis].selector_label: axis for axis in self.config.axes
        }

        self.ip = tk.StringVar(value=self.config.ip)
        self.connection_status = tk.StringVar(value="未连接")
        self.phase = tk.StringVar(value="等待连接")
        self.coordinate_guard_status = tk.StringVar(
            value="坐标事务：尚未连接；普通调试步进已锁定"
        )
        self.axis = tk.StringVar(value=next(iter(self.axis_selections)))
        self.step = tk.StringVar(value="50000")
        self.speed = tk.StringVar(value="5000")
        self.acceleration = tk.StringVar(value="10000")
        self.deceleration = tk.StringVar(value="10000")
        self.torque_limit = tk.StringVar(value="200")
        self.hold_seconds = tk.StringVar(value="3")
        self.armed = tk.BooleanVar(value=False)
        self.e952_escape = tk.BooleanVar(value=False)

        self._build()
        self._axis_selected()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(100, self._poll)

    def _build(self) -> None:
        self.root.title("三轴平台 - 安全轴调试窗口")
        self.root.geometry("1120x760")
        self.root.minsize(980, 680)

        style = ttk.Style(self.root)
        style.configure("Danger.TButton", foreground="#a00000")
        style.configure("Run.TButton", font=("Segoe UI", 11, "bold"))
        style.configure("Status.TLabel", font=("Segoe UI", 10, "bold"))

        connection = ttk.LabelFrame(self.root, text="控制器连接", padding=8)
        connection.pack(fill=tk.X, padx=10, pady=(10, 5))
        ttk.Label(connection, text="IP 地址").grid(row=0, column=0, padx=4)
        ttk.Entry(connection, textvariable=self.ip, width=18).grid(row=0, column=1, padx=4)
        ttk.Button(connection, text="连接", command=self._connect).grid(row=0, column=2, padx=4)
        ttk.Button(connection, text="断开", command=self._disconnect).grid(row=0, column=3, padx=4)
        ttk.Button(connection, text="刷新状态", command=lambda: self._refresh_axes(True)).grid(
            row=0, column=4, padx=4
        )
        ttk.Button(
            connection,
            text="停止并禁用全部轴",
            style="Danger.TButton",
            command=self._software_stop_all,
        ).grid(row=0, column=5, padx=12)
        ttk.Label(connection, textvariable=self.connection_status, style="Status.TLabel").grid(
            row=0, column=6, padx=8
        )
        connection.columnconfigure(7, weight=1)

        warning = ttk.LabelFrame(self.root, text="安全说明", padding=8)
        warning.pack(fill=tk.X, padx=10, pady=5)
        ttk.Label(
            warning,
            text=(
                "仅执行一次相对步进；运动前要求三节点正常、WDOG=0、三轴禁用、目标轴无报警。"
                "软件停止不是硬件急停。"
            ),
            foreground="#8a3200",
        ).pack(anchor=tk.W)
        ttk.Label(
            warning,
            text=(
                "控制器 UNITS=1，因此本窗口步幅单位为 counts。实测 X/Y 为 "
                "2000 counts/mm，Z 为 4000 counts/mm；"
                "Z 轴曾出现的 E952.0 已正向脱离并清除，若复现，普通模式仍会拒绝。"
            ),
            foreground="#8a3200",
        ).pack(anchor=tk.W, pady=(3, 0))
        ttk.Label(
            warning,
            text=(
                f"专家范围上限：步幅 {MAX_COMMISSIONING_DISTANCE:g}、速度 {MAX_COMMISSIONING_SPEED:g}、"
                f"加减速度 {MAX_COMMISSIONING_ACCELERATION:g}、保护扭矩 "
                f"{MAX_COMMISSIONING_TORQUE_PER_MILLE}‰、保持 {MAX_COMMISSIONING_HOLD_SECONDS:g} s。"
            ),
            foreground="#8a3200",
        ).pack(anchor=tk.W, pady=(3, 0))

        controls = ttk.LabelFrame(self.root, text="单次相对步进", padding=10)
        controls.pack(fill=tk.X, padx=10, pady=5)
        axis_values = list(self.axis_selections)
        fields = (
            ("轴号 - 物理轴 / 正方向", self.axis, "axis"),
            ("步幅 |counts|", self.step, "step"),
            ("速度 counts/s", self.speed, None),
            ("加速度 counts/s²", self.acceleration, None),
            ("减速度 counts/s²", self.deceleration, None),
            ("转矩保护 ‰", self.torque_limit, None),
            ("到位保持 s", self.hold_seconds, None),
        )
        for column, (label, variable, kind) in enumerate(fields):
            ttk.Label(controls, text=label).grid(row=0, column=column, padx=4, sticky=tk.W)
            if kind == "axis":
                widget = ttk.Combobox(
                    controls,
                    textvariable=variable,
                    values=axis_values,
                    state="readonly",
                    width=18,
                )
                self.axis_combo = widget
                widget.bind("<<ComboboxSelected>>", self._axis_selected)
            elif kind == "step":
                widget = ttk.Combobox(
                    controls,
                    textvariable=variable,
                    values=("10", "100", "1000", "5000", "10000", "25000", "50000", "100000"),
                    width=12,
                )
            else:
                widget = ttk.Entry(controls, textvariable=variable, width=13)
            widget.grid(row=1, column=column, padx=4, pady=(2, 8), sticky=tk.W)

        ttk.Checkbutton(
            controls,
            text="允许本次连接执行调试运动：我已确认急停、人员离开机构、机械行程和防坠措施",
            variable=self.armed,
        ).grid(row=2, column=0, columnspan=7, sticky=tk.W, padx=4, pady=(2, 8))

        self.escape_check = ttk.Checkbutton(
            controls,
            text=(
                "Z 轴（轴 2）专用：允许正向脱离 E952.0（禁止负向；不清报警、不修改限位参数）"
            ),
            variable=self.e952_escape,
            command=self._toggle_e952_escape,
            state=tk.DISABLED,
        )
        self.escape_check.grid(row=3, column=0, columnspan=7, sticky=tk.W, padx=4, pady=(0, 8))
        ttk.Label(
            controls,
            text=(
                f"脱离模式上限：+{MAX_E952_ESCAPE_DISTANCE:g} units，"
                f"{MAX_E952_ESCAPE_SPEED:g} units/s，"
                f"加减速度 {MAX_E952_ESCAPE_ACCELERATION:g}，"
                f"转矩 {MAX_E952_ESCAPE_TORQUE_PER_MILLE}‰，"
                f"保持 {MAX_E952_ESCAPE_HOLD_SECONDS:g} s。"
            ),
            foreground="#a00000",
        ).grid(row=4, column=0, columnspan=7, sticky=tk.W, padx=4, pady=(0, 8))
        ttk.Label(
            controls,
            textvariable=self.coordinate_guard_status,
            foreground="#805000",
            wraplength=1000,
        ).grid(row=5, column=0, columnspan=7, sticky=tk.W, padx=4, pady=(0, 8))

        buttons = ttk.Frame(controls)
        buttons.grid(row=6, column=0, columnspan=7, sticky=tk.W)
        self.negative_button = ttk.Button(
            buttons,
            text="执行负向 － 步进",
            style="Run.TButton",
            command=lambda: self._start_jog(-1),
        )
        self.negative_button.pack(side=tk.LEFT, padx=6)
        self.positive_button = ttk.Button(
            buttons,
            text="执行正向 ＋ 步进",
            style="Run.TButton",
            command=lambda: self._start_jog(1),
        )
        self.positive_button.pack(side=tk.LEFT, padx=6)
        ttk.Label(buttons, text="当前阶段：").pack(side=tk.LEFT, padx=(20, 3))
        ttk.Label(buttons, textvariable=self.phase, style="Status.TLabel").pack(side=tk.LEFT)

        status_frame = ttk.LabelFrame(self.root, text="三轴状态", padding=6)
        status_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=5)
        columns = (
            "axis",
            "enabled",
            "idle",
            "dpos",
            "mpos",
            "speed",
            "torque",
            "axis_status",
            "drive_status",
            "alarm",
        )
        self.axis_tree = ttk.Treeview(status_frame, columns=columns, show="headings", height=6)
        headings = {
            "axis": "轴",
            "enabled": "使能",
            "idle": "空闲",
            "dpos": "DPOS",
            "mpos": "MPOS",
            "speed": "MSPEED",
            "torque": "实际转矩",
            "axis_status": "AXISSTATUS",
            "drive_status": "6041",
            "alarm": "603F / 203F",
        }
        widths = {
            "axis": 80,
            "enabled": 65,
            "idle": 60,
            "dpos": 110,
            "mpos": 110,
            "speed": 95,
            "torque": 100,
            "axis_status": 100,
            "drive_status": 85,
            "alarm": 170,
        }
        for column in columns:
            self.axis_tree.heading(column, text=headings[column])
            self.axis_tree.column(column, width=widths[column], anchor=tk.CENTER)
        self.axis_tree.pack(fill=tk.BOTH, expand=True)

        log_frame = ttk.LabelFrame(self.root, text="调试日志", padding=5)
        log_frame.pack(fill=tk.BOTH, padx=10, pady=(5, 10))
        self.log_text = tk.Text(log_frame, height=10, wrap=tk.WORD, state=tk.DISABLED)
        self.log_text.pack(fill=tk.BOTH, expand=True)

    def _connect(self) -> None:
        if self.task is not None and self.task.running:
            messagebox.showwarning("运动进行中", "请先停止当前步进。", parent=self.root)
            return
        try:
            self.armed.set(False)
            self.e952_escape.set(False)
            self.coordinate_journal_ready = False
            self.coordinate_gate_reason = "正在连接并核对共享坐标检查点"
            self._axis_selected()
            self.connection_status.set("正在连接控制器")
            self.root.update_idletasks()
            info = self.controller.connect(self.ip.get().strip())
            report = ensure_ethercat_ready(
                self.controller,
                self.config.ethercat,
                self.config.axes,
                progress=self._connection_progress,
            )
            self.controller_info = info
            self.ethercat_reinitialized_on_connect = not report.already_ready
            self._initialize_coordinate_guard()
            self.connection_status.set(f"已连接 {info.model} / {info.firmware}")
            self.phase.set("已连接，等待解锁")
            self._axis_selected()
            bus = self.controller.read_bus_state(
                slot=self.config.ethercat.slot,
                expected_nodes=self.config.ethercat.expected_node_count,
            )
            self._log(
                f"连接成功：{info.model}，固件 {info.firmware}，ID {info.controller_id}；"
                f"EtherCAT 节点={bus.node_count}；"
                f"总线={'已就绪，零写入' if report.already_ready else '自动初始化完成'}"
            )
            if bus.node_count != self.config.ethercat.expected_node_count:
                self._log(
                    f"警告：当前不是 {self.config.ethercat.expected_node_count} 个 EtherCAT 节点，"
                    "步进预检将拒绝运动。"
                )
            self._refresh_axes(True)
        except Exception as exc:
            self.connection_status.set("连接失败")
            self.controller_info = None
            self.coordinate_journal_ready = False
            self.coordinate_gate_reason = "连接或坐标核对失败"
            self.coordinate_guard_status.set(
                "坐标事务：连接或坐标核对失败；普通调试步进已锁定"
            )
            self.controller.disconnect()
            self._report_error("连接失败", exc)

    def _connection_progress(self, message: str) -> None:
        self.connection_status.set(message)
        self._log("连接流程：" + message)
        self.root.update_idletasks()

    def _set_coordinate_gate(self, ready: bool, reason: str) -> None:
        self.coordinate_journal_ready = bool(ready)
        self.coordinate_gate_reason = str(reason)
        state = "已核对，可执行普通调试步进" if ready else "未核对，普通调试步进已锁定"
        self.coordinate_guard_status.set(f"坐标事务：{state}；{reason}")
        self._log(self.coordinate_guard_status.get())
        self._set_motion_buttons(
            not (self.task is not None and self.task.running)
        )

    def _initialize_coordinate_guard(self) -> None:
        if self.controller_info is None:
            self._set_coordinate_gate(False, "缺少当前控制器身份")
            return
        try:
            checkpoint = self.coordinate_store.load()
        except Exception as exc:
            self.coordinate_checkpoint = None
            self._set_coordinate_gate(False, f"共享坐标检查点损坏：{exc}")
            return
        self.coordinate_checkpoint = checkpoint
        if checkpoint is None:
            self._set_coordinate_gate(
                False,
                "没有共享坐标检查点；请先使用正式 UI 建立/确认工作坐标",
            )
            return
        errors = checkpoint_compatibility_errors(
            checkpoint,
            self.controller_info,
            self.config.axis_config,
        )
        if errors:
            self._set_coordinate_gate(
                False,
                "检查点与控制器/轴比例不兼容：" + "；".join(errors),
            )
            return
        try:
            states, drive_positions = capture_stable_coordinates(
                self.controller,
                self.config.axes,
                tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
            )
        except Exception as exc:
            initialization = (
                "本次执行过 EtherCAT 自动初始化；"
                if self.ethercat_reinitialized_on_connect
                else ""
            )
            self._set_coordinate_gate(
                False,
                initialization
                + "当前三轴不能完成无报警稳定核对："
                + str(exc)
                + "。仅精确 E952.0 的 Z+ 脱离模式可继续预检",
            )
            return
        continuity_errors = coordinate_offset_continuity_errors(
            checkpoint,
            states,
            drive_positions,
            tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
        )
        if continuity_errors:
            initialization = (
                "EtherCAT 自动初始化后" if self.ethercat_reinitialized_on_connect else ""
            )
            self._set_coordinate_gate(
                False,
                initialization
                + "控制器/驱动编码器偏移不连续："
                + "；".join(continuity_errors)
                + "；请回正式 UI 恢复工作坐标偏移",
            )
            return
        if checkpoint.phase != PHASE_STABLE:
            self._set_coordinate_gate(
                False,
                "共享检查点仍为 motion_in_progress；请先回正式 UI 采用当前坐标，"
                "普通调试步进不得绕过",
            )
            return
        if not checkpoint_matches_states(
            checkpoint,
            states,
            tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
        ):
            self._set_coordinate_gate(
                False,
                "当前坐标与最后稳定点不同但编码器偏移连续；"
                "请先回正式 UI 人工确认当前坐标",
            )
            return
        initialization = (
            "；本次 EtherCAT 自动初始化后已重新通过完整坐标核对"
            if self.ethercat_reinitialized_on_connect
            else ""
        )
        self._set_coordinate_gate(
            True,
            f"共享稳定检查点 #{checkpoint.sequence} 与当前三轴一致"
            + initialization,
        )

    def _mark_debug_motion_started(self, reason: str) -> None:
        if self.controller_info is None:
            raise SafetyError("缺少当前控制器身份，不能写入调试运动标记")
        checkpoint = self.coordinate_store.load()
        if checkpoint is None:
            raise SafetyError("没有共享坐标检查点，拒绝调试运动")
        errors = checkpoint_compatibility_errors(
            checkpoint,
            self.controller_info,
            self.config.axis_config,
        )
        if errors:
            raise SafetyError("共享坐标检查点不兼容：" + "；".join(errors))
        marked = self.coordinate_store.mark_motion_started(reason)
        self.coordinate_checkpoint = marked
        self._coordinate_motion_marked = True
        self._set_coordinate_gate(
            False,
            f"调试运动事务已标记为 motion_in_progress，序号 {marked.sequence}",
        )

    def _recover_coordinate_journal_after_debug_task(self, reason: str) -> None:
        if not self._coordinate_motion_marked:
            return
        self._coordinate_motion_marked = False
        checkpoint = self.coordinate_checkpoint
        if (
            checkpoint is None
            or self.controller_info is None
            or not self.controller.connected
        ):
            self._set_coordinate_gate(
                False,
                "调试任务结束后缺少控制器或检查点，保留 motion_in_progress",
            )
            return
        try:
            states, drive_positions = capture_stable_coordinates(
                self.controller,
                self.config.axes,
                tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
            )
            continuity_errors = coordinate_offset_continuity_errors(
                checkpoint,
                states,
                drive_positions,
                tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
            )
            if continuity_errors:
                raise SafetyError(
                    "控制器/驱动编码器偏移不连续："
                    + "；".join(continuity_errors)
                )
            saved = self.coordinate_store.save_stable(
                controller_info=self.controller_info,
                states=states,
                axis_configs=self.config.axis_config,
                drive_actual_positions=drive_positions,
                origin_defined=checkpoint.origin_defined,
                reason=reason,
            )
        except Exception as exc:
            self._set_coordinate_gate(
                False,
                "调试任务结束后未能建立稳定检查点，保留 motion_in_progress："
                + str(exc)
                + "；请回正式 UI 处理坐标",
            )
            return
        self.coordinate_checkpoint = saved
        self._set_coordinate_gate(
            True,
            f"调试任务结束后已保存共享稳定检查点 #{saved.sequence}",
        )

    def _disconnect(self) -> None:
        if self.task is not None and self.task.running:
            messagebox.showwarning(
                "运动进行中",
                "请先点击“停止并禁用全部轴”，等待任务结束后再断开。",
                parent=self.root,
            )
            return
        try:
            if self.controller.connected:
                errors = force_safe_stop(self.controller, self.config.axes)
                for error in errors:
                    self._log(f"断开清理警告：{error}")
            self.controller.disconnect()
            self.controller_info = None
            self.coordinate_checkpoint = None
            self.coordinate_journal_ready = False
            self.coordinate_gate_reason = "控制器已断开"
            self._coordinate_motion_marked = False
            self.ethercat_reinitialized_on_connect = False
            self.connection_status.set("未连接")
            self.phase.set("等待连接")
            self.coordinate_guard_status.set(
                "坐标事务：控制器已断开；普通调试步进已锁定"
            )
            self.armed.set(False)
            self.e952_escape.set(False)
            self._axis_selected()
            self._log("控制器已断开；已请求三轴停止、禁用和 WDOG=0。")
        except Exception as exc:
            self._report_error("断开失败", exc)

    def _start_jog(self, sign: int) -> None:
        if not self.controller.connected:
            messagebox.showwarning("未连接", "请先连接控制器。", parent=self.root)
            return
        if not self.armed.get():
            messagebox.showwarning("调试运动已锁定", "请先勾选安全确认。", parent=self.root)
            return
        if self.task is not None and self.task.running:
            messagebox.showwarning("运动进行中", "一次只能执行一个步进。", parent=self.root)
            return
        try:
            axis = self._selected_axis()
            axis_config = self.config.axis_config[axis]
            step = abs(self._float(self.step, "步幅"))
            speed = self._float(self.speed, "速度")
            escape_mode = bool(self.e952_escape.get())
            if not escape_mode and not self.coordinate_journal_ready:
                raise SafetyError(
                    "普通调试步进已被共享坐标事务锁定："
                    + self.coordinate_gate_reason
                )
            if escape_mode and self.coordinate_checkpoint is None:
                raise SafetyError(
                    "缺少共享坐标检查点，不能在无运动日志的情况下执行 E952 脱离"
                )
            request = JogRequest(
                axis=axis,
                distance=float(sign) * step,
                speed=speed,
                acceleration=self._float(self.acceleration, "加速度"),
                deceleration=self._float(self.deceleration, "减速度"),
                torque_limit_per_mille=self._int(self.torque_limit, "转矩保护"),
                hold_seconds=self._float(self.hold_seconds, "到位保持时间"),
                allow_e952_positive_escape=escape_mode,
            )
            physical_direction = axis_config.direction_label(sign)
            direction = f"{physical_direction}（{'正向' if sign > 0 else '负向'}）"
            estimated_revolutions = abs(request.distance) / 10000.0
            counts_per_mm = axis_config.counts_per_mm or 2000.0
            distance_mm = counts_to_mm(request.distance, counts_per_mm)
            speed_mm_s = counts_to_mm(request.speed, counts_per_mm)
            escape_text = ""
            title = "确认单次调试步进"
            if escape_mode:
                title = "确认轴 2 正向脱离 E952.0"
                escape_text = (
                    "\n脱离模式：仅放行 0x5444 / 0x09520952；"
                    "任何其他报警立即停止。\n"
                )
            confirmed = messagebox.askyesno(
                title,
                (
                    f"轴：{axis} - {axis_config.name}\n方向：{direction}\n"
                    f"步幅：{step:g} counts = {abs(distance_mm):g} mm\n"
                    f"速度：{request.speed:g} counts/s = {speed_mm_s:g} mm/s\n"
                    f"转矩保护：{request.torque_limit_per_mille}‰\n"
                    f"到位保持：{request.hold_seconds:g} s\n"
                    f"估算电机转角：约 {estimated_revolutions:g} 圈\n\n"
                    f"{escape_text}"
                    "确认机构周围无人、急停可用后继续。"
                ),
                parent=self.root,
            )
            if not confirmed:
                return

            self._mark_debug_motion_started(
                f"debug jog axis {axis}: {direction} Δ={request.distance:g} counts"
            )
            self.task = GuardedJogTask(
                self.controller,
                request,
                on_sample=lambda sample: self.events.put(("sample", sample)),
                on_finished=lambda result: self.events.put(("finished", result)),
            )
            self._set_motion_buttons(False)
            self.phase.set("预检")
            self._log(
                f"开始轴 {axis} {direction} 单次步进：{step:g} counts ({abs(distance_mm):g} mm)，"
                f"速度 {request.speed:g} counts/s，超时 {request.effective_timeout_seconds:g} s，"
                f"E952正向脱离={'是' if escape_mode else '否'}"
            )
            self.task.start()
        except Exception as exc:
            self.task = None
            if self.controller.connected and self._coordinate_motion_marked:
                self._recover_coordinate_journal_after_debug_task(
                    "debug jog failed to start"
                )
            self._set_motion_buttons(True)
            self._report_error("无法启动步进", exc)

    def _software_stop_all(self) -> None:
        if not self.controller.connected:
            return
        if self.task is not None and self.task.running:
            self.task.stop()
        self.phase.set("正在停止")
        self._set_motion_buttons(False)
        self._log("已请求停止当前任务，并开始三轴软件停止/禁用/WDOG=0。")

        def worker() -> None:
            errors = force_safe_stop(self.controller, self.config.axes)
            self.events.put(("stop_complete", errors))

        threading.Thread(target=worker, name="lpmc-ui-safe-stop", daemon=True).start()

    def _refresh_axes(self, report_errors: bool) -> None:
        if not self.controller.connected or (self.task is not None and self.task.running):
            return
        for axis in self.config.axes:
            try:
                state = self.controller.read_axis(axis)
                drive = self.controller.read_drive_node(axis)
                self._upsert_axis(state, drive)
            except Exception as exc:
                if report_errors:
                    self._report_error(f"读取轴 {axis} 失败", exc)
        self._last_refresh = time.monotonic()

    def _upsert_axis(self, state: AxisState, drive: DriveNodeState) -> None:
        torque = "N/A" if drive.actual_torque_per_mille is None else f"{drive.actual_torque_per_mille}‰"
        alarm = f"0x{(drive.standard_error_code or 0):04X} / 0x{(drive.manufacturer_fault_code or 0):08X}"
        values = (
            f"{self.config.axis_config[state.axis].name} ({state.axis})",
            "是" if state.enabled else "否",
            "是" if state.idle else "否",
            f"{state.command_position:.3f}",
            f"{state.feedback_position:.3f}",
            f"{state.feedback_speed:.3f}",
            torque,
            f"0x{state.status_word:X}",
            f"0x{(drive.status_word or 0):04X}",
            alarm,
        )
        iid = str(state.axis)
        if self.axis_tree.exists(iid):
            self.axis_tree.item(iid, values=values)
        else:
            self.axis_tree.insert("", tk.END, iid=iid, values=values)

    def _poll(self) -> None:
        while True:
            try:
                event, payload = self.events.get_nowait()
            except Empty:
                break
            if event == "sample":
                self._handle_sample(payload)  # type: ignore[arg-type]
            elif event == "finished":
                self._handle_finished(payload)  # type: ignore[arg-type]
            elif event == "stop_complete":
                self._handle_stop_complete(payload)  # type: ignore[arg-type]

        if (
            self.controller.connected
            and not (self.task is not None and self.task.running)
            and time.monotonic() - self._last_refresh >= self.config.poll_interval_ms / 1000.0
        ):
            self._refresh_axes(False)
        self.root.after(100, self._poll)

    def _handle_sample(self, sample: JogSample) -> None:
        phase_names = {
            "preflight": "预检通过",
            "enabling": "使能检查",
            "moving": "运动中",
            "holding": "到位保持",
            "finished": "清理完成",
        }
        self.phase.set(phase_names.get(sample.phase, sample.phase))
        self._upsert_axis(sample.axis_state, sample.drive_state)

    def _handle_finished(self, result: GuardedJogResult) -> None:
        self.task = None
        self._set_motion_buttons(True)
        report_description = "调试记录保存失败"
        try:
            report_path, digest = self._save_result(result)
            report_description = f"调试记录：{report_path}；SHA-256 {digest}"
        except Exception as exc:
            self._log(f"调试记录保存失败：{exc}")
        self._recover_coordinate_journal_after_debug_task(
            "debug jog finished safely"
            if result.succeeded
            else "debug jog stopped/failed after safe cleanup"
        )
        if result.succeeded:
            self.phase.set("完成并已禁用")
            movement = result.movement_axis
            delta = 0.0
            if movement is not None and result.before_axis is not None:
                delta = movement.feedback_position - result.before_axis.feedback_position
            axis_config = self.config.axis_config[result.request.axis]
            delta_mm = counts_to_mm(delta, axis_config.counts_per_mm or 2000.0)
            message = (
                f"步进完成；反馈位移 {delta:g} counts ({delta_mm:g} mm)；峰值转矩 "
                f"{result.max_abs_torque_per_mille}‰；WDOG=0，目标轴已禁用。"
            )
            if result.request.allow_e952_positive_escape:
                if result.e952_active_after:
                    self.phase.set("完成；E952仍在")
                    message += " E952.0 仍然存在，只允许继续执行轴 2 正向脱离。"
                else:
                    self.phase.set("完成；E952已清除")
                    message += " E952.0 已清除，后续恢复普通报警检查。"
                    self.e952_escape.set(False)
                    self._set_motion_buttons(True)
            self._log(message)
            if result.request.allow_e952_positive_escape and result.e952_active_after:
                messagebox.showwarning("脱离步进完成，限位仍在", message, parent=self.root)
            else:
                messagebox.showinfo("步进完成", message, parent=self.root)
        elif result.stopped_by_user:
            self.phase.set("用户停止")
            message = "步进已由用户停止，已执行停止、禁用和 WDOG=0 清理。"
            self._log(message)
            messagebox.showwarning("步进已停止", message, parent=self.root)
        else:
            self.phase.set("失败并已清理")
            details = result.failure or "未知错误"
            if result.cleanup_errors:
                details += "；清理错误：" + "；".join(result.cleanup_errors)
            self._log(f"步进失败：{details}")
            messagebox.showerror("步进被拒绝或失败", details, parent=self.root)
        self._log(report_description)
        self._refresh_axes(False)

    def _handle_stop_complete(self, errors: tuple[str, ...]) -> None:
        if errors:
            for error in errors:
                self._log(f"软件停止警告：{error}")
            self.phase.set("停止完成但有警告")
        else:
            self._log("三轴软件停止、禁用和 WDOG=0 已完成。")
            self.phase.set("已停止并禁用")
        if not (self.task is not None and self.task.running):
            self._set_motion_buttons(True)
            self._refresh_axes(False)

    def _save_result(self, result: GuardedJogResult) -> tuple[Path, str]:
        COMMISSIONING_BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().astimezone()
        filename = f"jog_axis{result.request.axis}_{timestamp.strftime('%Y%m%d_%H%M%S%z')}.json"
        path = COMMISSIONING_BACKUP_DIR / filename
        payload = {
            "captured_at": timestamp.isoformat(),
            "safety_note": "PC-side commissioning guard; not a safety-rated stop function",
            "result": result.to_dict(),
        }
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        path.write_bytes(data)
        return path, hashlib.sha256(data).hexdigest().upper()

    def _set_motion_buttons(self, enabled: bool) -> None:
        axis = self._selected_axis()
        axis_config = self.config.axis_config[axis]
        escape_active = self.e952_escape.get() and axis == 2
        positive_allowed = enabled and (
            self.coordinate_journal_ready or escape_active
        )
        negative_allowed = (
            enabled and self.coordinate_journal_ready and not escape_active
        )
        positive_state = tk.NORMAL if positive_allowed else tk.DISABLED
        negative_state = tk.NORMAL if negative_allowed else tk.DISABLED
        self.negative_button.configure(
            state=negative_state,
            text=f"执行 {axis_config.direction_label(-1)} 步进",
        )
        self.positive_button.configure(
            state=positive_state,
            text=f"执行 {axis_config.direction_label(1)} 步进",
        )

    def _axis_selected(self, _event: object | None = None) -> None:
        if self._selected_axis() == 2:
            self.escape_check.configure(state=tk.NORMAL)
        else:
            self.e952_escape.set(False)
            self.escape_check.configure(state=tk.DISABLED)
        self._set_motion_buttons(not (self.task is not None and self.task.running))

    def _toggle_e952_escape(self) -> None:
        if self.e952_escape.get():
            if self._selected_axis() != 2:
                self.e952_escape.set(False)
                return
            self.step.set(f"{MAX_E952_ESCAPE_DISTANCE:g}")
            self.speed.set(f"{MAX_E952_ESCAPE_SPEED:g}")
            self.acceleration.set(f"{MAX_E952_ESCAPE_ACCELERATION:g}")
            self.deceleration.set(f"{MAX_E952_ESCAPE_ACCELERATION:g}")
            self.torque_limit.set(str(MAX_E952_ESCAPE_TORQUE_PER_MILLE))
            self.hold_seconds.set(f"{MAX_E952_ESCAPE_HOLD_SECONDS:g}")
            self._log("已启用轴 2 E952.0 正向脱离模式；负向按钮已禁用。")
        self._set_motion_buttons(not (self.task is not None and self.task.running))

    def _selected_axis(self) -> int:
        selection = self.axis.get()
        try:
            return self.axis_selections[selection]
        except KeyError as exc:
            raise ValueError(f"未知轴选择：{selection!r}") from exc

    def _report_error(self, title: str, exc: BaseException) -> None:
        self._log(f"{title}：{exc}")
        messagebox.showerror(title, str(exc), parent=self.root)

    def _log(self, message: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, f"[{stamp}] {message}\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    @staticmethod
    def _float(variable: tk.StringVar, name: str) -> float:
        text = variable.get().strip()
        if not text:
            raise ValueError(f"{name}不能为空")
        return float(text)

    @staticmethod
    def _int(variable: tk.StringVar, name: str) -> int:
        text = variable.get().strip()
        if not text:
            raise ValueError(f"{name}不能为空")
        return int(text, 0)

    def _on_close(self) -> None:
        try:
            if self.task is not None and self.task.running:
                self.task.stop()
                self.task.join(3.0)
            if self.controller.connected:
                errors = force_safe_stop(self.controller, self.config.axes)
                for error in errors:
                    self._log(f"关闭清理警告：{error}")
                if self.task is not None and self.task.running:
                    self.task.join(2.0)
            self.controller.close()
        finally:
            self.root.destroy()


def main() -> None:
    root = tk.Tk()
    SafeJogUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
