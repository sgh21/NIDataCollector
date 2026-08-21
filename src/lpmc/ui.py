from __future__ import annotations

import math
import time
import tkinter as tk
from collections import deque
from pathlib import Path
from queue import Empty, SimpleQueue
from tkinter import messagebox, ttk

from .position_task import (
    PositionMoveRequest,
    PositionMoveResult,
    PositionMoveTask,
    force_safe_stop,
)
from .config import AxisConfig, MachineConfig
from .controller import ZMotionController
from .coordinates import (
    PHASE_MOTION_IN_PROGRESS,
    PHASE_STABLE,
    CoordinateCheckpoint,
    CoordinateCheckpointStore,
    build_coordinate_offset_repair_plan,
    capture_stable_coordinates,
    checkpoint_compatibility_errors,
    checkpoint_matches_states,
    interrupted_motion_continuity_errors,
)
from .conversion import (
    counts_to_mm,
    mm_to_counts,
    motor_rpm_from_command_speed,
    sv630n_profile_velocity_raw_from_command_speed,
    torque_nm_to_per_mille,
    torque_per_mille_to_nm,
    torque_per_mille_to_percent,
    torque_percent_to_per_mille,
)
from .errors import SafetyError, ZMotionError
from .ethercat import ensure_ethercat_ready
from .models import AxisState, ControllerInfo
from .realtime import TorqueFrame, TorqueSampler, symmetric_plot_scale
from .torque_task import ConstantTorqueRequest, ConstantTorqueResult, ConstantTorqueTask
from .ui_units import convert_linear_texts, convert_torque_text


ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / "config" / "machine.toml"
COORDINATE_STATE_PATH = ROOT / "backups" / "runtime" / "coordinate_state.json"
PLOT_SAMPLE_SECONDS = 0.02
PLOT_RENDER_MS = 33
PLOT_HISTORY_SECONDS = 10.0
AXIS_COLOURS = {0: "#2492ff", 1: "#ff9f1c", 2: "#21c55d"}
COORDINATE_CHECKPOINT_INTERVAL_SECONDS = 1.0
COORDINATE_TOLERANCE_COUNTS = 2.0
COORDINATE_STABLE_RETRY_ATTEMPTS = 5
COORDINATE_STABLE_RETRY_DELAY_SECONDS = 0.2


class SignalPlot(tk.Canvas):
    """Dependency-free, adaptive XYZ strip chart rendered by Tk Canvas."""

    def __init__(
        self,
        parent: tk.Misc,
        axis_names: dict[int, str],
        *,
        unit: str,
        minimum_scale: float,
    ) -> None:
        super().__init__(parent, background="#101820", highlightthickness=0, height=150)
        self.axis_names = axis_names
        self.unit = unit
        self.minimum_scale = float(minimum_scale)
        self.samples = {axis: deque(maxlen=1000) for axis in axis_names}
        self.status_text = "等待有效遥测样本"
        self.status_is_error = False
        self._dirty = True
        self.bind("<Configure>", lambda _event: self._mark_dirty())

    def add_sample(self, axis: int, monotonic_seconds: float, value: float) -> None:
        if axis not in self.samples or not math.isfinite(value):
            return
        self.samples[axis].append((float(monotonic_seconds), float(value)))
        self._dirty = True

    def set_status(self, text: str, *, error: bool = False) -> None:
        if text != self.status_text or error != self.status_is_error:
            self.status_text = text
            self.status_is_error = error
            self._dirty = True

    def clear(self) -> None:
        for values in self.samples.values():
            values.clear()
        self._dirty = True

    def redraw(self) -> None:
        if not self._dirty:
            return
        self._dirty = False
        self.delete("all")
        width = max(100, self.winfo_width())
        height = max(80, self.winfo_height())
        left, right, top, bottom = 64, 12, 12, 26
        plot_width = max(1, width - left - right)
        plot_height = max(1, height - top - bottom)
        all_points = [point for series in self.samples.values() for point in series]
        latest = max((point[0] for point in all_points), default=time.monotonic())
        earliest = latest - PLOT_HISTORY_SECONDS
        visible_values = [value for timestamp, value in all_points if timestamp >= earliest]
        scale = symmetric_plot_scale(visible_values, minimum=self.minimum_scale)

        for index in range(5):
            y = top + plot_height * index / 4
            value = scale * (1.0 - index / 2.0)
            colour = "#52616b" if index == 2 else "#283845"
            self.create_line(left, y, width - right, y, fill=colour)
            self.create_text(
                left - 5,
                y,
                text=self._format_axis_value(value, scale),
                fill="#b8c7d1",
                anchor=tk.E,
            )
        for index in range(6):
            x = left + plot_width * index / 5
            self.create_line(x, top, x, top + plot_height, fill="#20303d")
            seconds = -PLOT_HISTORY_SECONDS + PLOT_HISTORY_SECONDS * index / 5
            self.create_text(x, height - 8, text=f"{seconds:.0f}s", fill="#81939f")

        for axis, series in self.samples.items():
            points: list[float] = []
            for timestamp, value in series:
                if timestamp < earliest:
                    continue
                x = left + (timestamp - earliest) / PLOT_HISTORY_SECONDS * plot_width
                y = top + (scale - value) / (2.0 * scale) * plot_height
                points.extend((x, y))
            if len(points) >= 4:
                self.create_line(*points, fill=AXIS_COLOURS[axis], width=2, smooth=False)
        self.create_text(7, 6, text=self.unit, fill="#d7e3ea", anchor=tk.NW)
        if not all_points:
            self.create_text(
                left + plot_width / 2,
                top + plot_height / 2,
                text=self.status_text,
                fill="#ff7b72" if self.status_is_error else "#b8c7d1",
            )
        elif self.status_is_error:
            self.create_text(
                width - right,
                top,
                text=self.status_text,
                fill="#ff7b72",
                anchor=tk.NE,
            )

    @staticmethod
    def _format_axis_value(value: float, scale: float) -> str:
        absolute_scale = abs(scale)
        if absolute_scale >= 1000:
            return f"{value:+.0f}"
        if absolute_scale >= 100:
            return f"{value:+.1f}"
        if absolute_scale >= 10:
            return f"{value:+.2f}"
        return f"{value:+.3f}"

    def _mark_dirty(self) -> None:
        self._dirty = True


class TelemetryPlots(ttk.Frame):
    """Four synchronized XYZ charts using absolute MPOS for position."""

    def __init__(
        self,
        parent: tk.Misc,
        axis_names: dict[int, str],
        counts_per_mm: dict[int, float],
    ) -> None:
        super().__init__(parent)
        self.counts_per_mm = dict(counts_per_mm)
        self.accept_samples_after = 0.0
        definitions = (
            ("torque", "实际力矩", "N·m", 0.005),
            ("position", "编码器绝对位置（MPOS）", "mm", 0.01),
            ("speed", "反馈速度（MPOS 窗口估算/滤波）", "mm/s", 0.05),
            ("acceleration", "反馈加速度（滤波速度差分）", "mm/s²", 0.5),
        )
        self.plots: dict[str, SignalPlot] = {}
        for index, (key, title, unit, minimum_scale) in enumerate(definitions):
            container = ttk.LabelFrame(self, text=title, padding=3)
            container.grid(
                row=index // 2,
                column=index % 2,
                sticky=tk.NSEW,
                padx=2,
                pady=2,
            )
            plot = SignalPlot(
                container,
                axis_names,
                unit=unit,
                minimum_scale=minimum_scale,
            )
            plot.pack(fill=tk.BOTH, expand=True)
            self.plots[key] = plot
        for index in range(2):
            self.rowconfigure(index, weight=1)
            self.columnconfigure(index, weight=1)

    @property
    def torque(self) -> SignalPlot:
        return self.plots["torque"]

    def add_frame(
        self,
        frame: TorqueFrame,
        *,
        exclude_torque_axes: set[int] | None = None,
    ) -> None:
        if frame.monotonic_seconds < self.accept_samples_after:
            return
        excluded = exclude_torque_axes or set()
        for axis, reading in frame.readings.items():
            if axis in excluded:
                continue
            if reading.newton_metre is not None:
                self.plots["torque"].add_sample(
                    axis, frame.monotonic_seconds, reading.newton_metre
                )
        for axis, feedback in frame.kinematics.items():
            cpm = self.counts_per_mm[axis]
            if math.isfinite(feedback.feedback_position):
                self.plots["position"].add_sample(
                    axis,
                    frame.monotonic_seconds,
                    counts_to_mm(feedback.feedback_position, cpm),
                )
            estimated_speed = frame.estimated_feedback_speed_counts_s.get(axis)
            if estimated_speed is not None and math.isfinite(estimated_speed):
                self.plots["speed"].add_sample(
                    axis,
                    frame.monotonic_seconds,
                    counts_to_mm(estimated_speed, cpm),
                )
            acceleration = frame.feedback_acceleration_counts_s2.get(axis)
            if acceleration is not None:
                self.plots["acceleration"].add_sample(
                    axis,
                    frame.monotonic_seconds,
                    counts_to_mm(acceleration, cpm),
                )

    def add_torque_sample(self, axis: int, timestamp: float, newton_metre: float) -> None:
        if timestamp < self.accept_samples_after:
            return
        self.plots["torque"].add_sample(axis, timestamp, newton_metre)

    def clear(self) -> None:
        self.accept_samples_after = time.monotonic()
        for plot in self.plots.values():
            plot.clear()

    def set_status(self, text: str, *, error: bool = False) -> None:
        for plot in self.plots.values():
            plot.set_status(text, error=error)

    def redraw(self) -> None:
        for plot in self.plots.values():
            plot.redraw()


class MotionControlUI:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.config = MachineConfig.load(CONFIG_PATH)
        self.controller = ZMotionController()
        self.coordinate_store = CoordinateCheckpointStore(COORDINATE_STATE_PATH)
        self.coordinate_checkpoint: CoordinateCheckpoint | None = None
        self.controller_info: ControllerInfo | None = None
        self.coordinate_session_ready = False
        self.ethercat_reinitialized_on_connect = False
        self._latest_axis_states: dict[int, AxisState] = {}
        self._next_coordinate_checkpoint = 0.0
        self._coordinate_load_error = ""
        try:
            self.coordinate_checkpoint = self.coordinate_store.load()
        except Exception as exc:
            self._coordinate_load_error = str(exc)
        self.sampler: TorqueSampler | None = None
        self.position_task: PositionMoveTask | None = None
        self.torque_task: ConstantTorqueTask | None = None
        self.events: SimpleQueue[tuple[str, object]] = SimpleQueue()
        self._next_status_refresh = 0.0
        self._last_sampler_error = ""
        self._last_sampler_error_time = 0.0
        self._last_good_torque_frame_time = 0.0
        self._sampler_started_time = 0.0

        self.axis_selections = {
            self.config.axis_config[axis].selector_label: axis for axis in self.config.axes
        }
        axis_values = list(self.axis_selections)
        initial_axis = axis_values[0]

        self.ip = tk.StringVar(value=self.config.ip)
        self.connection_status = tk.StringVar(value="未连接")
        self.operation_status = tk.StringVar(value="就绪")

        self.position_axis = tk.StringVar(value=initial_axis)
        self.position_mode = tk.StringVar(value="相对")
        self.position_unit = tk.StringVar(value="mm")
        self.position_armed = tk.BooleanVar(value=False)
        self.position_coordinates_confirmed = tk.BooleanVar(value=False)
        self.coordinate_restore_confirmed = tk.BooleanVar(value=False)
        self.coordinate_offset_repair_confirmed = tk.BooleanVar(value=False)
        self.position_value = tk.StringVar(value="0.5")
        self.position_speed = tk.StringVar(value="1.0")
        self.position_acceleration = tk.StringVar(value="10.0")
        self.position_deceleration = tk.StringVar(value="10.0")
        self.position_min = tk.StringVar(value="")
        self.position_max = tk.StringVar(value="")
        self.position_torque_guard_percent = tk.StringVar(value="20.0")
        self.position_hold_seconds = tk.StringVar(value="0.0")
        self.position_preview = tk.StringVar(value="")
        self.position_value_label = tk.StringVar()
        self.position_speed_label = tk.StringVar()
        self.position_acceleration_label = tk.StringVar()
        self.position_deceleration_label = tk.StringVar()
        self.position_min_label = tk.StringVar()
        self.position_max_label = tk.StringVar()
        self.coordinate_status = tk.StringVar(
            value=(
                "坐标检查点读取失败：" + self._coordinate_load_error
                if self._coordinate_load_error
                else (
                    "已读取本机坐标检查点，连接控制器后核对"
                    if self.coordinate_checkpoint is not None
                    else "尚无坐标检查点；首次安全连接后建立"
                )
            )
        )

        self.torque_axis = tk.StringVar(value=initial_axis)
        self.torque_direction = tk.StringVar(value="+")
        self.torque_unit = tk.StringVar(value="%")
        self.torque_armed = tk.BooleanVar(value=False)
        torque_defaults = self.config.torque_defaults
        self.torque_target = tk.StringVar(value=f"{torque_defaults.target_percent:g}")
        self.torque_actual_guard_percent = tk.StringVar(
            value=f"{torque_defaults.max_actual_percent:g}"
        )
        self.torque_ramp_percent_s = tk.StringVar(
            value=f"{torque_defaults.ramp_percent_per_second:g}"
        )
        self.torque_fall_percent_s = tk.StringVar(
            value=f"{torque_defaults.torque_fall_percent_per_second:g}"
        )
        self.torque_hold_seconds = tk.StringVar(value=f"{torque_defaults.hold_seconds:g}")
        self.torque_guard_unit = tk.StringVar(value="mm")
        self.torque_displacement_guard = tk.StringVar(
            value=f"{torque_defaults.max_displacement_mm:g}"
        )
        self.torque_speed_guard = tk.StringVar(
            value=f"{torque_defaults.max_speed_mm_per_second:g}"
        )
        self.torque_preview = tk.StringVar(value="")
        self.torque_target_label = tk.StringVar()
        self.torque_displacement_label = tk.StringVar()
        self.torque_speed_label = tk.StringVar()

        self._position_unit_current = self.position_unit.get()
        self._torque_unit_current = self.torque_unit.get()
        self._torque_guard_unit_current = self.torque_guard_unit.get()

        self.live_torque = {
            axis: tk.StringVar(value=f"{self.config.axis_config[axis].name}: -- N·m")
            for axis in self.config.axes
        }
        self.torque_stream_status = tk.StringVar(value="采样未启动")

        self._build(axis_values)
        self._attach_previews()
        self._update_unit_labels()
        self._position_mode_changed()
        self._update_task_controls()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(PLOT_RENDER_MS, self._poll_ui)

    def _build(self, axis_values: list[str]) -> None:
        self.root.title("三轴平台运动控制 - ECI3428 / SV630N")
        self.root.geometry("1500x1000")
        self.root.minsize(1180, 850)

        style = ttk.Style(self.root)
        style.configure("Danger.TButton", foreground="#a00000")
        style.configure("Status.TLabel", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Torque.TLabel", font=("Consolas", 12, "bold"))

        connection = ttk.LabelFrame(self.root, text="控制器连接", padding=8)
        connection.pack(fill=tk.X, padx=10, pady=(10, 4))
        ttk.Label(connection, text="IP").pack(side=tk.LEFT)
        ttk.Entry(connection, textvariable=self.ip, width=17).pack(side=tk.LEFT, padx=5)
        ttk.Button(connection, text="连接并读取三轴", command=self._connect).pack(side=tk.LEFT, padx=3)
        ttk.Button(connection, text="安全断开", command=self._disconnect).pack(side=tk.LEFT, padx=3)
        ttk.Button(connection, text="刷新状态", command=lambda: self._refresh_axes(True)).pack(
            side=tk.LEFT, padx=3
        )
        ttk.Button(
            connection,
            text="三轴软件安全停止",
            style="Danger.TButton",
            command=self._software_stop_all,
        ).pack(side=tk.LEFT, padx=12)
        ttk.Label(connection, textvariable=self.connection_status, style="Status.TLabel").pack(
            side=tk.LEFT, padx=8
        )
        ttk.Label(connection, textvariable=self.operation_status).pack(side=tk.RIGHT, padx=8)

        chart_frame = ttk.LabelFrame(
            self.root,
            text="XYZ 实时遥测（50 Hz 采样 / 约 30 FPS Canvas 绘制 / 最近 10 s）",
            padding=6,
        )
        chart_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=4)
        cards = ttk.Frame(chart_frame)
        cards.pack(fill=tk.X)
        for axis in self.config.axes:
            ttk.Label(
                cards,
                textvariable=self.live_torque[axis],
                style="Torque.TLabel",
                foreground=AXIS_COLOURS[axis],
            ).pack(side=tk.LEFT, padx=(8, 28), pady=2)
        ttk.Label(cards, textvariable=self.torque_stream_status).pack(side=tk.RIGHT, padx=8)
        ttk.Button(
            cards,
            text="清空曲线",
            command=self._reset_telemetry_plots,
        ).pack(side=tk.RIGHT, padx=5)
        self.telemetry = TelemetryPlots(
            chart_frame,
            {axis: self.config.axis_config[axis].name for axis in self.config.axes},
            {
                axis: self._counts_per_mm(self.config.axis_config[axis])
                for axis in self.config.axes
            },
        )
        self.telemetry.pack(fill=tk.BOTH, expand=True)

        centre = ttk.Panedwindow(self.root, orient=tk.HORIZONTAL)
        centre.pack(fill=tk.BOTH, expand=True, padx=10, pady=4)
        status_frame = ttk.LabelFrame(centre, text="三轴状态", padding=5)
        controls = ttk.LabelFrame(centre, text="安全运动控制", padding=5)
        centre.add(status_frame, weight=3)
        centre.add(controls, weight=4)
        self._build_status(status_frame)

        notebook = ttk.Notebook(controls)
        notebook.pack(fill=tk.BOTH, expand=True)
        position_tab = ttk.Frame(notebook, padding=10)
        torque_tab = ttk.Frame(notebook, padding=10)
        notebook.add(position_tab, text="位置控制 CSP")
        notebook.add(torque_tab, text="恒力矩 CST")
        self._build_position_tab(position_tab, axis_values)
        self._build_torque_tab(torque_tab, axis_values)

        log_frame = ttk.LabelFrame(self.root, text="操作日志", padding=5)
        log_frame.pack(fill=tk.BOTH, padx=10, pady=(4, 10))
        self.log_text = tk.Text(log_frame, height=6, wrap=tk.WORD, state=tk.DISABLED)
        self.log_text.pack(fill=tk.BOTH, expand=True)

    def _build_status(self, parent: ttk.Frame) -> None:
        columns = ("axis", "mode", "enabled", "dpos", "mpos", "speed", "torque")
        self.axis_tree = ttk.Treeview(parent, columns=columns, show="headings", height=8)
        headings = {
            "axis": "轴",
            "mode": "ATYPE/模式",
            "enabled": "使能",
            "dpos": "DPOS counts / mm",
            "mpos": "MPOS counts / mm",
            "speed": "速度 counts/s / mm/s",
            "torque": "实际力矩 % / N·m",
        }
        widths = {"axis": 50, "mode": 85, "enabled": 55, "dpos": 145, "mpos": 145, "speed": 160, "torque": 135}
        for column in columns:
            self.axis_tree.heading(column, text=headings[column])
            self.axis_tree.column(column, width=widths[column], anchor=tk.CENTER)
        self.axis_tree.pack(fill=tk.BOTH, expand=True)

    def _build_position_tab(self, tab: ttk.Frame, axis_values: list[str]) -> None:
        axis = self._add_field(tab, 0, "轴", self.position_axis, tuple(axis_values))
        mode = self._add_field(tab, 1, "运动方式", self.position_mode, ("相对", "绝对"))
        unit = self._add_field(tab, 2, "控制单位", self.position_unit, ("mm", "counts"))
        self._add_field(tab, 3, self.position_value_label, self.position_value)
        self._add_field(tab, 4, self.position_speed_label, self.position_speed)
        self._add_field(tab, 5, self.position_acceleration_label, self.position_acceleration)
        self._add_field(tab, 6, self.position_deceleration_label, self.position_deceleration)
        self._add_field(tab, 7, "实际力矩保护（%）", self.position_torque_guard_percent)
        self._add_field(tab, 8, "到位保持（s）", self.position_hold_seconds)
        self.position_min_entry = self._add_field(
            tab, 9, self.position_min_label, self.position_min
        )
        self.position_max_entry = self._add_field(
            tab, 10, self.position_max_label, self.position_max
        )

        axis.bind("<<ComboboxSelected>>", self._position_axis_changed)
        mode.bind("<<ComboboxSelected>>", self._position_mode_changed)
        unit.bind("<<ComboboxSelected>>", self._position_unit_changed)
        ttk.Label(tab, textvariable=self.position_preview, foreground="#305a8d").grid(
            row=6, column=0, columnspan=4, sticky=tk.W, pady=(8, 4)
        )
        self.position_buttons = ttk.Frame(tab)
        self.position_buttons.grid(row=7, column=0, columnspan=4, sticky=tk.W, pady=4)
        self.position_negative_button = ttk.Button(
            self.position_buttons, command=lambda: self._start_position(-1)
        )
        self.position_negative_button.grid(row=0, column=0, padx=4)
        self.position_positive_button = ttk.Button(
            self.position_buttons, command=lambda: self._start_position(1)
        )
        self.position_positive_button.grid(row=0, column=1, padx=4)
        self.position_absolute_button = ttk.Button(
            self.position_buttons,
            text="执行绝对位置运动",
            command=lambda: self._start_position(None),
        )
        self.position_absolute_button.grid(row=0, column=0, columnspan=2, padx=4)
        self.position_stop_button = ttk.Button(
            self.position_buttons,
            text="停止位置任务",
            style="Danger.TButton",
            command=self._stop_position,
        )
        self.position_stop_button.grid(row=0, column=2, padx=4)

        safety = ttk.Frame(tab)
        safety.grid(row=8, column=0, columnspan=4, sticky=tk.W, pady=(5, 2))
        ttk.Checkbutton(
            safety,
            text="解锁位置控制：已确认急停、硬限位、轴映射、行程和机械防护",
            variable=self.position_armed,
        ).pack(side=tk.LEFT)
        self.position_coordinate_check = ttk.Checkbutton(
            safety,
            text="绝对模式：已确认当前坐标基准及软件最小/最大边界",
            variable=self.position_coordinates_confirmed,
        )
        self.position_coordinate_check.pack(side=tk.LEFT, padx=(14, 0))
        ttk.Label(
            tab,
            text=(
                "相对模式不使用绝对软边界；绝对模式的目标和边界基于控制器 DPOS，"
                "不是硬限位或机械零点。任务会在预检时读取最新 DPOS，再计算实际位移。"
                "正式位置任务的物理硬上限为单次 50 mm、速度 5 mm/s、加减速度 "
                "50 mm/s²；按各轴比例换算后 X/Y 为 100000 counts，Z 为 200000 counts。"
            ),
            foreground="#805000",
            wraplength=700,
        ).grid(row=9, column=0, columnspan=4, sticky=tk.W, pady=(8, 0))

        coordinates = ttk.LabelFrame(tab, text="工作原点与掉电坐标恢复", padding=7)
        coordinates.grid(
            row=10, column=0, columnspan=4, sticky=tk.EW, pady=(10, 0)
        )
        ttk.Label(
            coordinates,
            textvariable=self.coordinate_status,
            foreground="#305a8d",
            wraplength=680,
        ).grid(row=0, column=0, columnspan=4, sticky=tk.W, pady=(0, 5))
        self.coordinate_set_origin_button = ttk.Button(
            coordinates,
            text="设当前位置为三轴工作原点",
            command=self._set_work_origin,
        )
        self.coordinate_set_origin_button.grid(row=1, column=0, padx=4, sticky=tk.W)
        self.coordinate_restore_button = ttk.Button(
            coordinates,
            text="恢复掉电前坐标（不运动）",
            command=self._restore_checkpoint_coordinates,
        )
        self.coordinate_restore_button.grid(row=1, column=1, padx=4, sticky=tk.W)
        self.coordinate_return_button = ttk.Button(
            coordinates,
            text="所选轴回工作原点",
            command=self._return_selected_axis_to_origin,
        )
        self.coordinate_return_button.grid(row=1, column=2, padx=4, sticky=tk.W)
        self.coordinate_adopt_button = ttk.Button(
            coordinates,
            text="采用当前坐标为稳定点（不运动/不清零）",
            command=self._adopt_current_coordinates_after_interrupted_motion,
        )
        self.coordinate_adopt_button.grid(
            row=2, column=0, columnspan=2, padx=4, pady=(6, 0), sticky=tk.W
        )
        self.coordinate_offset_repair_button = ttk.Button(
            coordinates,
            text="恢复工作坐标偏移（不运动）",
            command=self._repair_work_coordinate_offsets_after_bus_reset,
        )
        self.coordinate_offset_repair_button.grid(
            row=2, column=2, padx=4, pady=(6, 0), sticky=tk.W
        )
        ttk.Checkbutton(
            coordinates,
            text="恢复确认：掉电后机构未滑动/下坠，保存坐标仍代表当前物理位置",
            variable=self.coordinate_restore_confirmed,
            command=self._update_task_controls,
        ).grid(row=3, column=0, columnspan=4, sticky=tk.W, pady=(6, 0))
        ttk.Checkbutton(
            coordinates,
            text=(
                "偏移恢复确认：运动中断和外部操作期间 ECI3428/三台驱动器均未断电或重启"
            ),
            variable=self.coordinate_offset_repair_confirmed,
            command=self._update_task_controls,
        ).grid(row=4, column=0, columnspan=4, sticky=tk.W, pady=(4, 0))
        ttk.Label(
            coordinates,
            text=(
                "设原点和恢复坐标只修改 DPOS/MPOS，不会驱动电机。突然掉电发生在运动中时，"
                "检查点保持“运动中”并禁止恢复旧坐标；若确认期间没有掉电，可在排除报警后"
                "采用当前坐标，程序会严格核对控制器与驱动编码器的位置连续性。"
                "无法通过连续性检查时必须重新回零或人工确认后重新设原点。"
                "三轴回原点请逐轴执行，以便人工选择安全顺序。"
            ),
            foreground="#805000",
            wraplength=700,
        ).grid(row=5, column=0, columnspan=4, sticky=tk.W, pady=(6, 0))

    def _build_torque_tab(self, tab: ttk.Frame, axis_values: list[str]) -> None:
        axis = self._add_field(tab, 0, "轴", self.torque_axis, tuple(axis_values))
        direction = self._add_field(tab, 1, "输出方向", self.torque_direction, ("+", "-"))
        unit = self._add_field(tab, 2, "目标单位", self.torque_unit, ("%", "N·m"))
        self._add_field(tab, 3, self.torque_target_label, self.torque_target)
        self._add_field(tab, 4, "实际力矩保护（%）", self.torque_actual_guard_percent)
        self._add_field(tab, 5, "S 曲线最大升矩（%/s）", self.torque_ramp_percent_s)
        self._add_field(tab, 6, "目标保持时间（s）", self.torque_hold_seconds)
        self._add_field(tab, 7, "正常卸矩速率（%/s）", self.torque_fall_percent_s)
        guard_unit = self._add_field(
            tab, 8, "位移/速度保护单位", self.torque_guard_unit, ("mm", "counts")
        )
        self._add_field(
            tab, 9, self.torque_displacement_label, self.torque_displacement_guard
        )
        self._add_field(tab, 10, self.torque_speed_label, self.torque_speed_guard)

        axis.bind("<<ComboboxSelected>>", self._torque_axis_changed)
        direction.bind("<<ComboboxSelected>>", self._torque_direction_changed)
        unit.bind("<<ComboboxSelected>>", self._torque_unit_changed)
        guard_unit.bind("<<ComboboxSelected>>", self._torque_guard_unit_changed)
        ttk.Label(tab, textvariable=self.torque_preview, foreground="#7a3fb0").grid(
            row=6, column=0, columnspan=4, sticky=tk.W, pady=(8, 4)
        )
        buttons = ttk.Frame(tab)
        buttons.grid(row=7, column=0, columnspan=4, sticky=tk.W, pady=4)
        self.torque_start_button = ttk.Button(
            buttons, text="启动恒力矩任务", command=self._start_torque
        )
        self.torque_start_button.pack(
            side=tk.LEFT, padx=4
        )
        ttk.Button(
            buttons, text="力矩归零并停止", style="Danger.TButton", command=self._stop_torque
        ).pack(side=tk.LEFT, padx=4)
        ttk.Checkbutton(
            tab,
            text="解锁力矩控制：已确认急停、力矩/速度/位移保护、机械支撑和人员撤离",
            variable=self.torque_armed,
        ).grid(row=8, column=0, columnspan=4, sticky=tk.W, pady=(5, 2))
        ttk.Label(
            tab,
            text=(
                "1.27 N·m 为电机额定转矩；百分比与 N·m 可互换。最大速度是同时用于"
                "PC 反馈守护和 SV630N 驱动器限速的物理输入；程序自动换算 0x607F 与"
                "0x2007:14/15。通过 1% 命令链探测后，力矩按平滑 S 曲线上升；只有目标"
                "DAC 与 0x6071 确认到达后才开始保持计时，保持期间命令恒定，正常结束时"
                "平滑卸矩。该模式不是末端恒力闭环；未接触时仍可能持续加速。"
                "Z 轴启动时仍会确认重力风险。"
            ),
            foreground="#805000",
            wraplength=700,
        ).grid(row=9, column=0, columnspan=4, sticky=tk.W, pady=(8, 0))

    @staticmethod
    def _add_field(
        parent: ttk.Frame,
        index: int,
        label: str | tk.StringVar,
        variable: tk.StringVar,
        choices: tuple[str, ...] | None = None,
    ) -> ttk.Widget:
        row = (index // 4) * 2
        column = index % 4
        label_options = {"textvariable": label} if isinstance(label, tk.StringVar) else {"text": label}
        ttk.Label(parent, **label_options).grid(row=row, column=column, padx=4, sticky=tk.W)
        if choices is None:
            widget: ttk.Widget = ttk.Entry(parent, textvariable=variable, width=20)
        else:
            widget = ttk.Combobox(
                parent, textvariable=variable, values=choices, state="readonly", width=18
            )
        widget.grid(row=row + 1, column=column, padx=4, pady=(0, 7), sticky=tk.W)
        return widget

    def _attach_previews(self) -> None:
        for variable in (
            self.position_axis,
            self.position_unit,
            self.position_value,
            self.position_speed,
            self.position_acceleration,
            self.position_deceleration,
        ):
            variable.trace_add("write", lambda *_args: self._update_position_preview())
        for variable in (
            self.torque_axis,
            self.torque_direction,
            self.torque_unit,
            self.torque_target,
            self.torque_guard_unit,
            self.torque_speed_guard,
        ):
            variable.trace_add("write", lambda *_args: self._update_torque_preview())
        self._update_position_preview()
        self._update_torque_preview()

    def _position_unit_changed(self, _event: object | None = None) -> None:
        new_unit = self.position_unit.get()
        old_unit = self._position_unit_current
        if new_unit == old_unit:
            return
        variables = (
            self.position_value,
            self.position_speed,
            self.position_acceleration,
            self.position_deceleration,
            self.position_min,
            self.position_max,
        )
        try:
            cpm = self._counts_per_mm(self._axis_config(self.position_axis))
            converted = convert_linear_texts(
                (variable.get() for variable in variables), old_unit, new_unit, cpm
            )
        except Exception as exc:
            self.position_unit.set(old_unit)
            self._report_error("无法切换位置单位", exc)
            return
        for variable, value in zip(variables, converted, strict=True):
            variable.set(value)
        self._position_unit_current = new_unit
        self._update_unit_labels()
        self._log(f"位置输入已从 {old_unit} 同步换算为 {new_unit}")

    def _torque_unit_changed(self, _event: object | None = None) -> None:
        new_unit = self.torque_unit.get()
        old_unit = self._torque_unit_current
        if new_unit == old_unit:
            return
        try:
            rating = self._rated_torque(self._axis_config(self.torque_axis))
            converted = convert_torque_text(
                self.torque_target.get(), old_unit, new_unit, rating
            )
        except Exception as exc:
            self.torque_unit.set(old_unit)
            self._report_error("无法切换力矩单位", exc)
            return
        self.torque_target.set(converted)
        self._torque_unit_current = new_unit
        self._update_unit_labels()
        self._log(f"目标力矩已从 {old_unit} 同步换算为 {new_unit}")

    def _torque_guard_unit_changed(self, _event: object | None = None) -> None:
        new_unit = self.torque_guard_unit.get()
        old_unit = self._torque_guard_unit_current
        if new_unit == old_unit:
            return
        variables = (
            self.torque_displacement_guard,
            self.torque_speed_guard,
        )
        try:
            cpm = self._counts_per_mm(self._axis_config(self.torque_axis))
            converted = convert_linear_texts(
                (variable.get() for variable in variables), old_unit, new_unit, cpm
            )
        except Exception as exc:
            self.torque_guard_unit.set(old_unit)
            self._report_error("无法切换力矩保护单位", exc)
            return
        for variable, value in zip(variables, converted, strict=True):
            variable.set(value)
        self._torque_guard_unit_current = new_unit
        self._update_unit_labels()
        self._log(f"力矩位移/速度保护已从 {old_unit} 同步换算为 {new_unit}")

    def _update_unit_labels(self) -> None:
        position_unit = self.position_unit.get()
        quantity = "相对步幅" if self.position_mode.get() == "相对" else "绝对目标位置"
        self.position_value_label.set(f"{quantity}（{position_unit}）")
        self.position_speed_label.set(f"速度（{position_unit}/s）")
        self.position_acceleration_label.set(f"加速度（{position_unit}/s²）")
        self.position_deceleration_label.set(f"减速度（{position_unit}/s²）")
        self.position_min_label.set(f"绝对软件最小位置（{position_unit}）")
        self.position_max_label.set(f"绝对软件最大位置（{position_unit}）")
        self.torque_target_label.set(f"目标力矩幅值（{self.torque_unit.get()}）")
        guard_unit = self.torque_guard_unit.get()
        self.torque_displacement_label.set(f"最大位移（{guard_unit}）")
        self.torque_speed_label.set(f"最大速度（{guard_unit}/s）")

    def _position_axis_changed(self, _event: object | None = None) -> None:
        self.position_armed.set(False)
        self.position_coordinates_confirmed.set(False)
        config = self._axis_config(self.position_axis)
        self.position_negative_button.configure(text=f"执行 {config.direction_label(-1)} 步进")
        self.position_positive_button.configure(text=f"执行 {config.direction_label(1)} 步进")
        self._update_position_preview()

    def _torque_axis_changed(self, _event: object | None = None) -> None:
        self.torque_armed.set(False)
        self._update_torque_preview()

    def _torque_direction_changed(self, _event: object | None = None) -> None:
        self.torque_armed.set(False)
        self._update_torque_preview()

    def _position_mode_changed(self, _event: object | None = None) -> None:
        absolute = self.position_mode.get() == "绝对"
        self.position_armed.set(False)
        self.position_coordinates_confirmed.set(False)
        state = tk.NORMAL if absolute else tk.DISABLED
        self.position_min_entry.configure(state=state)
        self.position_max_entry.configure(state=state)
        if absolute:
            self.position_negative_button.grid_remove()
            self.position_positive_button.grid_remove()
            self.position_absolute_button.grid()
            self.position_coordinate_check.pack(side=tk.LEFT, padx=(14, 0))
        else:
            self.position_absolute_button.grid_remove()
            self.position_negative_button.grid()
            self.position_positive_button.grid()
            self.position_coordinate_check.pack_forget()
        self._update_unit_labels()
        self._position_axis_changed()
        self._update_task_controls()

    def _update_position_preview(self) -> None:
        try:
            config = self._axis_config(self.position_axis)
            value = self._float(self.position_value, "位置")
            speed = self._float(self.position_speed, "速度")
            acceleration = self._float(self.position_acceleration, "加速度")
            if self.position_unit.get() == "mm":
                counts = mm_to_counts(value, self._counts_per_mm(config))
                counts_s = mm_to_counts(speed, self._counts_per_mm(config))
                counts_s2 = mm_to_counts(acceleration, self._counts_per_mm(config))
                self.position_preview.set(
                    f"换算：{value:g} mm = {counts:g} counts；{speed:g} mm/s = "
                    f"{counts_s:g} counts/s；{acceleration:g} mm/s² = {counts_s2:g} counts/s²"
                )
            else:
                millimetres = counts_to_mm(value, self._counts_per_mm(config))
                mm_s = counts_to_mm(speed, self._counts_per_mm(config))
                mm_s2 = counts_to_mm(acceleration, self._counts_per_mm(config))
                self.position_preview.set(
                    f"换算：{value:g} counts = {millimetres:g} mm；{speed:g} counts/s = "
                    f"{mm_s:g} mm/s；{acceleration:g} counts/s² = {mm_s2:g} mm/s²"
                )
        except Exception:
            self.position_preview.set("请输入有效位置和速度")

    def _update_torque_preview(self) -> None:
        try:
            config = self._axis_config(self.torque_axis)
            rating = self._rated_torque(config)
            value = self._float(self.torque_target, "目标力矩")
            if value <= 0:
                raise ValueError("目标力矩幅值必须为正数")
            if self.torque_unit.get() == "%":
                per_mille = torque_percent_to_per_mille(value)
            else:
                per_mille = torque_nm_to_per_mille(value, rating)
            if self.torque_direction.get() == "-":
                per_mille = -per_mille
            speed = self._float(self.torque_speed_guard, "最大速度")
            if self.torque_guard_unit.get() == "mm":
                speed = mm_to_counts(speed, self._counts_per_mm(config))
            command_counts_per_revolution = self._command_counts_per_motor_revolution(config)
            rpm = motor_rpm_from_command_speed(speed, command_counts_per_revolution)
            raw = sv630n_profile_velocity_raw_from_command_speed(
                speed, command_counts_per_revolution
            )
            self.torque_preview.set(
                f"目标换算：{per_mille}‰ = {torque_per_mille_to_percent(per_mille):g}% = "
                f"{torque_per_mille_to_nm(per_mille, rating):.5f} N·m；"
                f"方向 {config.direction_label(1 if per_mille > 0 else -1)}；"
                f"硬限速 {max(1, math.floor(rpm + 1e-12))} rpm，0x607F={raw}"
            )
        except Exception:
            self.torque_preview.set("请输入有效目标力矩和最大速度")

    def _initialize_coordinate_session(self, info: ControllerInfo) -> None:
        self.controller_info = info
        self.coordinate_session_ready = False
        self.coordinate_restore_confirmed.set(False)
        self.coordinate_offset_repair_confirmed.set(False)
        try:
            checkpoint = self.coordinate_store.load()
        except Exception as exc:
            self.coordinate_checkpoint = None
            self.coordinate_status.set(
                "坐标检查点损坏，已禁止恢复；可在确认当前位置后重新设工作原点："
                + str(exc)
            )
            self._log("坐标检查点读取失败：" + str(exc))
            self._update_task_controls()
            return

        self.coordinate_checkpoint = checkpoint
        if checkpoint is None:
            try:
                states, drive_positions = capture_stable_coordinates(
                    self.controller,
                    self.config.axes,
                    tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
                )
                checkpoint = self.coordinate_store.save_stable(
                    controller_info=info,
                    states=states,
                    axis_configs=self.config.axis_config,
                    drive_actual_positions=drive_positions,
                    origin_defined=False,
                    reason="first safe connection",
                )
            except Exception as exc:
                self.coordinate_status.set("首次坐标检查点建立失败：" + str(exc))
                self._log("首次坐标检查点建立失败：" + str(exc))
                self._update_task_controls()
                return
            self.coordinate_checkpoint = checkpoint
            self.coordinate_session_ready = True
            self._latest_axis_states.update({state.axis: state for state in states})
            self.coordinate_status.set(
                "已建立首次稳定坐标检查点；尚未定义工作原点"
            )
            self._log("已建立首次稳定坐标检查点（未定义工作原点）")
            self._update_task_controls()
            return

        errors = checkpoint_compatibility_errors(
            checkpoint, info, self.config.axis_config
        )
        if errors:
            self.coordinate_status.set(
                "坐标检查点与当前控制器/轴比例不兼容，禁止恢复：" + "；".join(errors)
            )
            self._log("坐标检查点兼容性检查失败：" + "；".join(errors))
            self._update_task_controls()
            return
        if checkpoint.phase != PHASE_STABLE:
            initialization_text = (
                "；本次连接执行过 EtherCAT 自动初始化，必须重新核对工作坐标偏移"
                if self.ethercat_reinitialized_on_connect
                else ""
            )
            self.coordinate_status.set(
                "上次记录停留在“运动中”，可能在运动时断电；禁止恢复旧坐标，"
                "若确认未掉电且已排除报警，可严格验证后采用当前坐标；否则必须"
                "重新回零或人工确认后重新设工作原点"
                + initialization_text
            )
            self._log("坐标恢复被拒绝：上次检查点为运动中")
            messagebox.showwarning(
                "检测到未完成的运动记录",
                "上次坐标记录停留在“运动中”，可能发生了运动中断电或异常退出。\n\n"
                "为避免把旧坐标写回已经移动的平台，本次不提供直接恢复。\n"
                "如果确认运动中断和限位脱离期间没有整机掉电，请先排除驱动报警，"
                "先使用“采用当前坐标为稳定点”；若程序提示坐标偏移被重置，"
                "勾选未断电确认后使用“恢复工作坐标偏移”。\n"
                "如果不能确认未掉电或连续性检查失败，请重新回零，或在人工确认"
                "机械位置后重新设置三轴工作原点。",
                parent=self.root,
            )
            self._update_task_controls()
            return

        try:
            states, _drive_positions = capture_stable_coordinates(
                self.controller,
                self.config.axes,
                tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
            )
        except Exception as exc:
            self.coordinate_status.set("当前三轴不满足坐标核对条件：" + str(exc))
            self._log("当前坐标核对失败：" + str(exc))
            self._update_task_controls()
            return
        self._latest_axis_states.update({state.axis: state for state in states})
        if checkpoint_matches_states(
            checkpoint, states, tolerance_counts=COORDINATE_TOLERANCE_COUNTS
        ):
            self.coordinate_session_ready = True
            origin_text = "工作原点已定义" if checkpoint.origin_defined else "尚未定义工作原点"
            self.coordinate_status.set(
                f"当前坐标与可信检查点一致（序号 {checkpoint.sequence}，{origin_text}）"
            )
            self._log("当前坐标与本机可信检查点一致")
        else:
            self.coordinate_status.set(
                f"检测到可信掉电前检查点（序号 {checkpoint.sequence}），但控制器当前"
                " DPOS/MPOS 不一致；确认机构掉电后没有滑动，再执行“恢复掉电前坐标”"
            )
            self._log("控制器坐标与掉电前检查点不同，等待人工确认恢复")
            self._prompt_coordinate_restore_after_mismatch(checkpoint, states)
        self._update_task_controls()

    def _prompt_coordinate_restore_after_mismatch(
        self,
        checkpoint: CoordinateCheckpoint,
        states: tuple[AxisState, ...],
    ) -> None:
        current_by_axis = {state.axis: state for state in states}
        lines: list[str] = []
        for saved in checkpoint.axes:
            current = current_by_axis[saved.axis]
            dpos_delta = current.command_position - saved.command_position
            mpos_delta = current.feedback_position - saved.feedback_position
            lines.append(
                f"{saved.name}: DPOS 当前 {current.command_position:g} / "
                f"保存 {saved.command_position:g} / Δ {dpos_delta:+g} counts；"
                f"MPOS 当前 {current.feedback_position:g} / "
                f"保存 {saved.feedback_position:g} / Δ {mpos_delta:+g} counts"
            )
        restore = messagebox.askyesno(
            "检测到疑似重新上电",
            "判定结果：疑似重新上电或控制器坐标被重置。\n"
            f"判定依据：至少一轴 DPOS/MPOS 与最后稳定点相差超过 "
            f"{COORDINATE_TOLERANCE_COUNTS:g} counts。\n"
            "这是坐标差异推断，不是独立的硬件上电信号。\n\n"
            + "\n".join(lines)
            + f"\n\n最后保存时间：{checkpoint.saved_at_utc}\n"
            "是否恢复掉电前坐标？\n\n"
            "选择“是”只会写回 DPOS/MPOS，不会驱动平台运动。"
            "仅在确认掉电期间机构没有滑移或下坠时选择“是”。\n"
            "选择“否”将保留现有手动恢复选项，并继续锁定所有运动。",
            icon=messagebox.WARNING,
            parent=self.root,
        )
        if not restore:
            self.coordinate_status.set(
                f"疑似重新上电；用户暂不恢复检查点 #{checkpoint.sequence}。"
                "手动恢复选项已保留，运动继续锁定"
            )
            self._log("疑似重新上电：用户选择暂不恢复掉电前坐标")
            return
        try:
            restored = self._restore_coordinate_checkpoint_transaction(
                checkpoint,
                reason="operator accepted startup coordinate restore prompt",
            )
        except Exception as exc:
            self.coordinate_session_ready = False
            self.coordinate_checkpoint = checkpoint
            self.coordinate_status.set(
                "上电提示中的坐标恢复失败；手动恢复选项已保留，运动继续锁定："
                + str(exc)
            )
            self._log("上电提示恢复掉电前坐标失败：" + str(exc))
            messagebox.showerror(
                "恢复掉电前坐标失败",
                str(exc),
                parent=self.root,
            )
            return
        self.coordinate_restore_confirmed.set(False)
        self.coordinate_checkpoint = restored
        self.coordinate_session_ready = True
        self.coordinate_status.set(
            f"已从上电提示恢复掉电前坐标，检查点 #{restored.sequence}"
        )
        self.operation_status.set("掉电前坐标已恢复（平台未运动）")
        self._log(
            f"用户在上电提示中确认恢复，检查点 #{restored.sequence}"
        )

    def _restore_coordinate_checkpoint_transaction(
        self,
        checkpoint: CoordinateCheckpoint,
        *,
        reason: str,
    ) -> CoordinateCheckpoint:
        self._require_connected()
        if checkpoint.phase != PHASE_STABLE:
            raise SafetyError("没有可恢复的稳定坐标检查点")
        if self.controller_info is None:
            raise SafetyError("缺少当前控制器身份")
        errors = checkpoint_compatibility_errors(
            checkpoint,
            self.controller_info,
            self.config.axis_config,
        )
        if errors:
            raise SafetyError("检查点不兼容：" + "；".join(errors))
        current_states, _current_drive_positions = capture_stable_coordinates(
            self.controller,
            self.config.axes,
            tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
        )
        original_coordinates = {
            state.axis: (
                state.command_position,
                state.feedback_position,
            )
            for state in current_states
        }
        coordinates_changed = False
        try:
            self.controller.set_axes_coordinates(
                {
                    saved.axis: (
                        saved.command_position,
                        saved.feedback_position,
                    )
                    for saved in checkpoint.axes
                },
                verify_tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
            )
            coordinates_changed = True
            time.sleep(0.1)
            states, _drive_positions = capture_stable_coordinates(
                self.controller,
                self.config.axes,
                tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
            )
            if not checkpoint_matches_states(
                checkpoint,
                states,
                tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
            ):
                raise SafetyError("恢复后的稳定 DPOS/MPOS 与检查点不一致")
            self.coordinate_checkpoint = checkpoint
            return self._save_stable_coordinate_checkpoint(
                reason,
                origin_defined=checkpoint.origin_defined,
                allow_unready=True,
            )
        except Exception as exc:
            self.coordinate_session_ready = False
            self.coordinate_checkpoint = checkpoint
            if coordinates_changed:
                try:
                    self.controller.set_axes_coordinates(
                        original_coordinates,
                        verify_tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
                    )
                except Exception as rollback_exc:
                    raise SafetyError(
                        f"恢复坐标失败：{exc}；原坐标回滚也失败：{rollback_exc}"
                    ) from exc
            raise

    def _save_stable_coordinate_checkpoint(
        self,
        reason: str,
        *,
        origin_defined: bool | None = None,
        allow_unready: bool = False,
    ) -> CoordinateCheckpoint:
        if not self.controller.connected or self.controller_info is None:
            raise SafetyError("控制器未连接，不能保存坐标检查点")
        if not self.coordinate_session_ready and not allow_unready:
            raise SafetyError("当前坐标会话尚未确认，不能覆盖已有检查点")
        states, drive_positions = capture_stable_coordinates(
            self.controller,
            self.config.axes,
            tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
        )
        if (
            self.coordinate_checkpoint is not None
            and self.coordinate_checkpoint.phase == PHASE_STABLE
            and not checkpoint_matches_states(
                self.coordinate_checkpoint,
                states,
                tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
            )
        ):
            self.coordinate_checkpoint = self.coordinate_store.mark_motion_started(
                "coordinate change detected before stable save: " + reason
            )
        if origin_defined is None:
            origin_defined = bool(
                self.coordinate_checkpoint is not None
                and self.coordinate_checkpoint.origin_defined
            )
        checkpoint = self.coordinate_store.save_stable(
            controller_info=self.controller_info,
            states=states,
            axis_configs=self.config.axis_config,
            drive_actual_positions=drive_positions,
            origin_defined=origin_defined,
            reason=reason,
        )
        self.coordinate_checkpoint = checkpoint
        self.coordinate_session_ready = True
        self._latest_axis_states.update({state.axis: state for state in states})
        origin_text = "工作原点已定义" if checkpoint.origin_defined else "未定义工作原点"
        self.coordinate_status.set(
            f"可信坐标已保存：序号 {checkpoint.sequence}，{origin_text}，原因：{reason}"
        )
        return checkpoint

    def _mark_coordinate_motion_started(self, reason: str) -> None:
        if not self.coordinate_session_ready:
            raise SafetyError(
                "当前坐标尚未确认。请先恢复掉电前坐标或重新设工作原点，再启动运动"
            )
        checkpoint = self.coordinate_checkpoint
        if checkpoint is None:
            raise SafetyError("没有可用的坐标检查点，拒绝启动运动")
        if checkpoint.phase != PHASE_STABLE:
            try:
                checkpoint = self._save_stable_coordinate_checkpoint_with_retry(
                    "pre-motion reconciliation after completed task"
                )
            except Exception as exc:
                raise SafetyError(
                    "上一任务结束后坐标检查点仍为“运动中”，并且当前三轴无法通过"
                    f"严格稳定复核，拒绝启动新运动：{exc}"
                ) from exc
            self._log(
                f"启动新运动前已重新确认三轴稳定，检查点 #{checkpoint.sequence}"
            )
        if checkpoint.phase != PHASE_STABLE:
            raise SafetyError("坐标检查点重新确认后仍不是稳定状态，拒绝启动运动")
        checkpoint = self.coordinate_store.mark_motion_started(reason)
        self.coordinate_checkpoint = checkpoint
        self.coordinate_status.set(
            f"运动事务已标记：序号 {checkpoint.sequence}；若此时掉电将禁止自动恢复"
        )

    def _save_stable_coordinate_checkpoint_with_retry(
        self,
        reason: str,
        *,
        attempts: int = COORDINATE_STABLE_RETRY_ATTEMPTS,
        retry_delay_seconds: float = COORDINATE_STABLE_RETRY_DELAY_SECONDS,
    ) -> CoordinateCheckpoint:
        if attempts < 1:
            raise ValueError("坐标稳定检查重试次数必须至少为 1")
        failures: list[str] = []
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                return self._save_stable_coordinate_checkpoint(reason)
            except Exception as exc:
                last_error = exc
                failures.append(f"第 {attempt} 次：{type(exc).__name__}: {exc}")
                if attempt < attempts:
                    time.sleep(retry_delay_seconds)
        assert last_error is not None
        raise SafetyError(
            f"连续 {attempts} 次未能建立稳定坐标检查点；"
            f"最后错误：{failures[-1]}"
        ) from last_error

    def _recover_stable_checkpoint_after_task(self, reason: str) -> None:
        if not self.controller.connected or not self.coordinate_session_ready:
            return
        try:
            checkpoint = self._save_stable_coordinate_checkpoint_with_retry(reason)
        except Exception as exc:
            self.coordinate_status.set(
                "任务结束后经过稳定等待仍未能建立检查点；保留“运动中”标记。"
                "同一连接内的下一次运动会先重新严格复核，掉电重连仍禁止自动恢复："
                + str(exc)
            )
            self._log("坐标检查点保持为运动中（稳定重试已耗尽）：" + str(exc))
        else:
            self._log(f"已保存稳定坐标检查点 #{checkpoint.sequence}：{reason}")

    def _launch_position_task(
        self,
        request: PositionMoveRequest,
        *,
        operation_text: str,
        log_text: str,
        checkpoint_reason: str,
    ) -> None:
        self._mark_coordinate_motion_started(checkpoint_reason)
        try:
            self.position_task = PositionMoveTask(
                self.controller,
                request,
                on_sample=lambda sample: self.events.put(("position_sample", sample)),
                on_finished=lambda result: self.events.put(("position_finished", result)),
            )
            self._update_task_controls()
            self.position_task.start()
        except Exception:
            self.position_task = None
            self._recover_stable_checkpoint_after_task("position task failed to start")
            self._update_task_controls()
            raise
        self.operation_status.set(operation_text)
        self._log(log_text)

    def _set_work_origin(self) -> None:
        if not self._require_position_unlock() or not self._require_idle_tasks():
            return
        try:
            self._require_connected()
            states, _drive_positions = capture_stable_coordinates(
                self.controller,
                self.config.axes,
                tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
            )
            lines = []
            for state in states:
                config = self.config.axis_config[state.axis]
                lines.append(
                    f"{config.name}: DPOS {state.command_position:g} counts / "
                    f"{counts_to_mm(state.command_position, self._counts_per_mm(config)):g} mm，"
                    f"MPOS {state.feedback_position:g} counts"
                )
            confirmed = messagebox.askyesno(
                "确认设置三轴工作原点",
                "将把当前稳定位置定义为 X/Y/Z 的工作坐标 0。\n"
                "该操作只修改 DPOS/MPOS，不会使电机运动。\n\n"
                + "\n".join(lines)
                + "\n\n确认机械位置正确且三轴均可作为工作原点后继续。",
                icon=messagebox.WARNING,
                parent=self.root,
            )
            if not confirmed:
                self._log("用户取消设置工作原点")
                return
            original_coordinates = {
                state.axis: (
                    state.command_position,
                    state.feedback_position,
                )
                for state in states
            }
            coordinates_changed = False
            try:
                self.controller.set_axes_coordinates(
                    {axis: (0.0, 0.0) for axis in self.config.axes},
                    verify_tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
                )
                coordinates_changed = True
                time.sleep(0.1)
                zero_states, _zero_drive_positions = capture_stable_coordinates(
                    self.controller,
                    self.config.axes,
                    tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
                )
                if any(
                    abs(state.command_position) > COORDINATE_TOLERANCE_COUNTS
                    or abs(state.feedback_position) > COORDINATE_TOLERANCE_COUNTS
                    for state in zero_states
                ):
                    raise SafetyError("工作原点写入后 DPOS/MPOS 没有稳定在零点")
                checkpoint = self._save_stable_coordinate_checkpoint(
                    "operator set three-axis work origin",
                    origin_defined=True,
                    allow_unready=True,
                )
            except Exception as exc:
                if coordinates_changed:
                    try:
                        self.controller.set_axes_coordinates(
                            original_coordinates,
                            verify_tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
                        )
                    except Exception as rollback_exc:
                        raise SafetyError(
                            f"设置原点失败：{exc}；原坐标回滚也失败：{rollback_exc}"
                        ) from exc
                raise
            self.coordinate_restore_confirmed.set(False)
            self._log(f"三轴工作原点已设置并持久化，检查点 #{checkpoint.sequence}")
            self.operation_status.set("三轴工作原点已设置（未运动）")
            self._refresh_axes(False)
            self._update_task_controls()
        except Exception as exc:
            self._report_error("设置工作原点失败", exc)

    def _restore_checkpoint_coordinates(self) -> None:
        if not self._require_position_unlock() or not self._require_idle_tasks():
            return
        try:
            self._require_connected()
            if not self.coordinate_restore_confirmed.get():
                raise SafetyError("必须先确认掉电后机构没有滑动或下坠")
            checkpoint = self.coordinate_store.load()
            if checkpoint is None or checkpoint.phase != PHASE_STABLE:
                raise SafetyError("没有可恢复的稳定坐标检查点")
            if self.controller_info is None:
                raise SafetyError("缺少当前控制器身份")
            errors = checkpoint_compatibility_errors(
                checkpoint, self.controller_info, self.config.axis_config
            )
            if errors:
                raise SafetyError("检查点不兼容：" + "；".join(errors))
            lines = []
            for saved in checkpoint.axes:
                lines.append(
                    f"{saved.name}: DPOS {saved.command_position:g} / "
                    f"{counts_to_mm(saved.command_position, saved.counts_per_mm):g} mm，"
                    f"MPOS {saved.feedback_position:g}"
                )
            confirmed = messagebox.askyesno(
                "确认恢复掉电前坐标",
                "即将把下面的可信检查点写回控制器 DPOS/MPOS。\n"
                "不会驱动电机，但错误恢复会导致后续绝对运动坐标错误。\n\n"
                + "\n".join(lines)
                + f"\n\n保存时间：{checkpoint.saved_at_utc}\n"
                "仅在确认掉电后机构未发生机械位移时继续。",
                icon=messagebox.WARNING,
                parent=self.root,
            )
            if not confirmed:
                self._log("用户取消恢复掉电前坐标")
                return
            restored = self._restore_coordinate_checkpoint_transaction(
                checkpoint,
                reason="operator restored coordinates after power cycle",
            )
            self.coordinate_restore_confirmed.set(False)
            self._log(f"掉电前坐标已恢复并复核，检查点 #{restored.sequence}")
            self.operation_status.set("掉电前坐标已恢复（平台未运动）")
            self._refresh_axes(False)
            self._update_task_controls()
        except Exception as exc:
            self._report_error("恢复掉电前坐标失败", exc)

    def _adopt_current_coordinates_after_interrupted_motion(self) -> None:
        if not self._require_position_unlock() or not self._require_idle_tasks():
            return
        try:
            self._require_connected()
            checkpoint = self.coordinate_store.load()
            if (
                checkpoint is None
                or checkpoint.phase != PHASE_MOTION_IN_PROGRESS
            ):
                raise SafetyError("没有可采用当前坐标的未完成运动记录")
            if self.controller_info is None:
                raise SafetyError("缺少当前控制器身份")
            compatibility_errors = checkpoint_compatibility_errors(
                checkpoint,
                self.controller_info,
                self.config.axis_config,
            )
            if compatibility_errors:
                raise SafetyError(
                    "检查点不兼容：" + "；".join(compatibility_errors)
                )

            states, drive_positions = capture_stable_coordinates(
                self.controller,
                self.config.axes,
                tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
            )
            continuity_errors = interrupted_motion_continuity_errors(
                checkpoint,
                states,
                drive_positions,
                tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
            )
            if continuity_errors:
                raise SafetyError(
                    "控制器/驱动编码器位置连续性检查失败："
                    + "；".join(continuity_errors)
                    + "。若确认期间无整机掉电，请改用“恢复工作坐标偏移”"
                )

            current_by_axis = {state.axis: state for state in states}
            lines: list[str] = []
            for saved in checkpoint.axes:
                current = current_by_axis[saved.axis]
                delta = current.feedback_position - saved.feedback_position
                lines.append(
                    f"{saved.name}: 保存 MPOS {saved.feedback_position:g}，"
                    f"当前 {current.feedback_position:g}，"
                    f"Δ {delta:+g} counts / "
                    f"{counts_to_mm(delta, saved.counts_per_mm):+.6g} mm；"
                    f"编码器偏移连续"
                )
            confirmed = messagebox.askyesno(
                "确认采用当前坐标",
                "仅适用于运动被限位/安全守护中断，但控制器和驱动器期间没有"
                "整机掉电的情况。\n\n"
                "程序已确认三轴禁能、空闲、CSP、无报警、坐标稳定，并且"
                "控制器 DPOS/MPOS 相对驱动器实际位置的偏移与中断前一致。\n\n"
                + "\n".join(lines)
                + f"\n\n未完成运动：{checkpoint.reason}\n"
                "确认期间没有整机掉电，并采用当前 DPOS/MPOS 作为新的稳定点？\n\n"
                "该操作不写控制器坐标、不清零原点、不移动平台；只更新本机"
                "稳定检查点并解除运动锁定。",
                icon=messagebox.WARNING,
                parent=self.root,
            )
            if not confirmed:
                self._log("用户取消采用中断运动后的当前坐标")
                return

            verified_states, verified_drive_positions = capture_stable_coordinates(
                self.controller,
                self.config.axes,
                tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
            )
            verified_by_axis = {state.axis: state for state in verified_states}
            for state in states:
                verified = verified_by_axis[state.axis]
                if (
                    abs(
                        verified.command_position
                        - state.command_position
                    )
                    > COORDINATE_TOLERANCE_COUNTS
                    or abs(
                        verified.feedback_position
                        - state.feedback_position
                    )
                    > COORDINATE_TOLERANCE_COUNTS
                ):
                    raise SafetyError(
                        f"确认期间轴 {state.axis} 坐标发生变化，保持运动锁定"
                    )
                before_drive = drive_positions.get(state.axis)
                after_drive = verified_drive_positions.get(state.axis)
                if (
                    before_drive is None
                    or after_drive is None
                    or abs(after_drive - before_drive)
                    > COORDINATE_TOLERANCE_COUNTS
                ):
                    raise SafetyError(
                        f"确认期间轴 {state.axis} 驱动器位置发生变化或不可用，"
                        "保持运动锁定"
                    )
            continuity_errors = interrupted_motion_continuity_errors(
                checkpoint,
                verified_states,
                verified_drive_positions,
                tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
            )
            if continuity_errors:
                raise SafetyError(
                    "确认后的控制器/驱动编码器位置连续性检查失败："
                    + "；".join(continuity_errors)
                )

            adopted = self.coordinate_store.save_stable(
                controller_info=self.controller_info,
                states=verified_states,
                axis_configs=self.config.axis_config,
                drive_actual_positions=verified_drive_positions,
                origin_defined=checkpoint.origin_defined,
                reason="operator adopted current coordinates after interrupted motion",
            )
            self.coordinate_checkpoint = adopted
            self.coordinate_session_ready = True
            self.coordinate_restore_confirmed.set(False)
            self.coordinate_offset_repair_confirmed.set(False)
            self._latest_axis_states.update(
                {state.axis: state for state in verified_states}
            )
            self.coordinate_status.set(
                f"已采用当前坐标并建立稳定检查点 #{adopted.sequence}；"
                "未移动、未清零，原工作坐标保持"
            )
            self.operation_status.set("当前坐标已确认为稳定点（平台未运动）")
            self._log(
                f"已采用中断运动后的当前坐标，稳定检查点 #{adopted.sequence}"
            )
            self._refresh_axes(False)
            self._update_task_controls()
        except Exception as exc:
            self.coordinate_session_ready = False
            self._report_error("采用当前坐标失败", exc)
            self._update_task_controls()

    def _repair_work_coordinate_offsets_after_bus_reset(self) -> None:
        if not self._require_position_unlock() or not self._require_idle_tasks():
            return
        checkpoint: CoordinateCheckpoint | None = None
        try:
            self._require_connected()
            if not self.coordinate_offset_repair_confirmed.get():
                raise SafetyError(
                    "必须确认运动中断和外部操作期间控制器/三台驱动器均未断电或重启"
                )
            checkpoint = self.coordinate_store.load()
            if (
                checkpoint is None
                or checkpoint.phase != PHASE_MOTION_IN_PROGRESS
            ):
                raise SafetyError("没有可执行偏移恢复的未完成运动记录")
            if self.controller_info is None:
                raise SafetyError("缺少当前控制器身份")
            compatibility_errors = checkpoint_compatibility_errors(
                checkpoint,
                self.controller_info,
                self.config.axis_config,
            )
            if compatibility_errors:
                raise SafetyError(
                    "检查点不兼容：" + "；".join(compatibility_errors)
                )

            states, drive_positions = capture_stable_coordinates(
                self.controller,
                self.config.axes,
                tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
            )
            plan = build_coordinate_offset_repair_plan(
                checkpoint,
                states,
                drive_positions,
                tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
            )
            affected = tuple(item for item in plan if item.requires_write)
            if not affected:
                raise SafetyError(
                    "当前控制器/驱动编码器偏移没有超过 2 counts；"
                    "无需恢复偏移，请使用“采用当前坐标为稳定点”"
                )

            lines: list[str] = []
            for item in plan:
                marker = "将修复" if item.requires_write else "无需写入"
                lines.append(
                    f"{item.name}: 当前 DPOS/MPOS "
                    f"{item.current_command_position:g}/"
                    f"{item.current_feedback_position:g}，驱动 "
                    f"{item.current_drive_actual_position}；保存偏移 "
                    f"{item.saved_command_offset:+g}/"
                    f"{item.saved_feedback_offset:+g}；目标 "
                    f"{item.target_command_position:g}/"
                    f"{item.target_feedback_position:g}；调整 "
                    f"{item.command_adjustment:+g}/"
                    f"{item.feedback_adjustment:+g} counts "
                    f"({counts_to_mm(item.feedback_adjustment, item.counts_per_mm):+.6g} mm，"
                    f"{marker})"
                )
            confirmed = messagebox.askyesno(
                "确认恢复工作坐标偏移",
                "该操作只用于软件故障或 EtherCAT 重新初始化导致 DPOS/MPOS "
                "与驱动位置重新对齐，而控制器和驱动器期间没有断电的情况。\n\n"
                + "\n".join(lines)
                + f"\n\n未完成运动：{checkpoint.reason}\n"
                "确认上述驱动位置仍代表同一连续编码器坐标，并恢复原工作坐标偏移？\n\n"
                "程序只修改标记为“将修复”的轴 DPOS/MPOS，不发运动命令；"
                "写入后会回读验证，失败时尝试回滚。",
                icon=messagebox.WARNING,
                parent=self.root,
            )
            if not confirmed:
                self._log("用户取消恢复中断运动后的工作坐标偏移")
                return

            verified_states, verified_drive_positions = capture_stable_coordinates(
                self.controller,
                self.config.axes,
                tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
            )
            preview_by_axis = {state.axis: state for state in states}
            for verified in verified_states:
                preview = preview_by_axis[verified.axis]
                if (
                    abs(
                        verified.command_position
                        - preview.command_position
                    )
                    > COORDINATE_TOLERANCE_COUNTS
                    or abs(
                        verified.feedback_position
                        - preview.feedback_position
                    )
                    > COORDINATE_TOLERANCE_COUNTS
                ):
                    raise SafetyError(
                        f"确认期间轴 {verified.axis} 坐标发生变化，拒绝恢复偏移"
                    )
                before_drive = drive_positions.get(verified.axis)
                after_drive = verified_drive_positions.get(verified.axis)
                if (
                    before_drive is None
                    or after_drive is None
                    or abs(after_drive - before_drive)
                    > COORDINATE_TOLERANCE_COUNTS
                ):
                    raise SafetyError(
                        f"确认期间轴 {verified.axis} 驱动器位置发生变化或不可用，"
                        "拒绝恢复偏移"
                    )

            verified_plan = build_coordinate_offset_repair_plan(
                checkpoint,
                verified_states,
                verified_drive_positions,
                tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
            )
            verified_affected = tuple(
                item for item in verified_plan if item.requires_write
            )
            if {item.axis for item in verified_affected} != {
                item.axis for item in affected
            }:
                raise SafetyError("确认期间需要修复的轴集合发生变化")

            original_coordinates = {
                state.axis: (
                    state.command_position,
                    state.feedback_position,
                )
                for state in verified_states
                if state.axis in {item.axis for item in verified_affected}
            }
            target_coordinates = {
                item.axis: (
                    item.target_command_position,
                    item.target_feedback_position,
                )
                for item in verified_affected
            }
            coordinates_changed = False
            try:
                self.controller.set_axes_coordinates(
                    target_coordinates,
                    verify_tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
                )
                coordinates_changed = True
                time.sleep(0.1)
                repaired_states, repaired_drive_positions = (
                    capture_stable_coordinates(
                        self.controller,
                        self.config.axes,
                        tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
                    )
                )
                for axis, before_drive in verified_drive_positions.items():
                    after_drive = repaired_drive_positions.get(axis)
                    if (
                        before_drive is None
                        or after_drive is None
                        or abs(after_drive - before_drive)
                        > COORDINATE_TOLERANCE_COUNTS
                    ):
                        raise SafetyError(
                            f"坐标写入期间轴 {axis} 驱动器位置发生变化，拒绝确认恢复"
                        )
                continuity_errors = interrupted_motion_continuity_errors(
                    checkpoint,
                    repaired_states,
                    repaired_drive_positions,
                    tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
                )
                if continuity_errors:
                    raise SafetyError(
                        "偏移恢复后的回读仍不连续："
                        + "；".join(continuity_errors)
                    )
                repaired = self.coordinate_store.save_stable(
                    controller_info=self.controller_info,
                    states=repaired_states,
                    axis_configs=self.config.axis_config,
                    drive_actual_positions=repaired_drive_positions,
                    origin_defined=checkpoint.origin_defined,
                    reason=(
                        "operator restored work-coordinate offsets after "
                        "bus/controller coordinate reset"
                    ),
                )
            except Exception as exc:
                self.coordinate_session_ready = False
                self.coordinate_checkpoint = checkpoint
                if coordinates_changed:
                    try:
                        self.controller.set_axes_coordinates(
                            original_coordinates,
                            verify_tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
                        )
                    except Exception as rollback_exc:
                        raise SafetyError(
                            f"恢复工作坐标偏移失败：{exc}；"
                            f"原坐标回滚也失败：{rollback_exc}"
                        ) from exc
                raise

            self.coordinate_checkpoint = repaired
            self.coordinate_session_ready = True
            self.coordinate_restore_confirmed.set(False)
            self.coordinate_offset_repair_confirmed.set(False)
            self._latest_axis_states.update(
                {state.axis: state for state in repaired_states}
            )
            repaired_axes = ", ".join(
                self.config.axis_config[item.axis].name
                for item in verified_affected
            )
            self.coordinate_status.set(
                f"工作坐标偏移已恢复并建立稳定检查点 #{repaired.sequence}；"
                f"修复轴：{repaired_axes}；平台未运动"
            )
            self.operation_status.set("工作坐标偏移已恢复（平台未运动）")
            self._log(
                f"已恢复工作坐标偏移，修复轴 {repaired_axes}，"
                f"稳定检查点 #{repaired.sequence}"
            )
            self._refresh_axes(False)
            self._update_task_controls()
        except Exception as exc:
            self.coordinate_session_ready = False
            if checkpoint is not None:
                self.coordinate_checkpoint = checkpoint
            self._report_error("恢复工作坐标偏移失败", exc)
            self._update_task_controls()

    def _return_selected_axis_to_origin(self) -> None:
        if not self._require_position_unlock() or not self._require_idle_tasks():
            return
        try:
            self._require_connected()
            checkpoint = self.coordinate_checkpoint
            if (
                not self.coordinate_session_ready
                or checkpoint is None
                or checkpoint.phase != PHASE_STABLE
                or not checkpoint.origin_defined
            ):
                raise SafetyError("工作原点尚未定义，或当前坐标尚未恢复/确认")
            axis = self._selected_axis(self.position_axis)
            config = self.config.axis_config[axis]
            cpm = self._counts_per_mm(config)
            state = self.controller.read_axis(axis, config.rated_torque_nm)
            if state.enabled or not state.idle or state.status_word:
                raise SafetyError(
                    f"轴 {axis} 必须禁能、空闲且 AXISSTATUS=0 才能回工作原点"
                )
            distance = -state.command_position
            if abs(distance) <= COORDINATE_TOLERANCE_COUNTS:
                self.operation_status.set(f"{config.name} 已在工作原点")
                self._log(f"轴 {axis}/{config.name} 已在工作原点，无需运动")
                return
            unit = self.position_unit.get()
            speed = self._float(self.position_speed, "速度")
            acceleration = self._float(self.position_acceleration, "加速度")
            deceleration = self._float(self.position_deceleration, "减速度")
            if unit == "mm":
                speed = mm_to_counts(speed, cpm)
                acceleration = mm_to_counts(acceleration, cpm)
                deceleration = mm_to_counts(deceleration, cpm)
            limits = self.config.position_limits
            margin = max(COORDINATE_TOLERANCE_COUNTS, abs(distance) * 0.001)
            low = min(state.command_position, 0.0) - margin
            high = max(state.command_position, 0.0) + margin
            request = PositionMoveRequest(
                axis=axis,
                target_position=0.0,
                speed=speed,
                acceleration=acceleration,
                deceleration=deceleration,
                torque_limit_per_mille=torque_percent_to_per_mille(
                    self._float(self.position_torque_guard_percent, "力矩保护")
                ),
                hold_seconds=self._float(
                    self.position_hold_seconds, "到位保持时间"
                ),
                soft_limit_min=low,
                soft_limit_max=high,
                max_distance_counts=mm_to_counts(limits.max_step_mm, cpm),
                max_speed_counts_s=mm_to_counts(
                    limits.max_speed_mm_per_second, cpm
                ),
                max_acceleration_counts_s2=mm_to_counts(
                    limits.max_acceleration_mm_per_second2, cpm
                ),
            )
            confirmed = messagebox.askyesno(
                "确认回工作原点",
                f"轴：{axis} - {config.name}\n"
                f"当前 DPOS：{state.command_position:g} counts = "
                f"{counts_to_mm(state.command_position, cpm):g} mm\n"
                "目标工作坐标：0\n"
                f"实际位移：{distance:g} counts = {counts_to_mm(distance, cpm):g} mm\n"
                f"速度：{counts_to_mm(speed, cpm):g} mm/s\n\n"
                "确认运动路径、机械限位和人员撤离后继续。",
                icon=messagebox.WARNING,
                parent=self.root,
            )
            if not confirmed:
                self._log("用户取消回工作原点")
                return
            self._launch_position_task(
                request,
                operation_text=f"轴 {axis} 正在回工作原点",
                log_text=(
                    f"启动轴 {axis}/{config.name} 回工作原点："
                    f"Δ={distance:g} counts ({counts_to_mm(distance, cpm):g} mm)"
                ),
                checkpoint_reason=f"return axis {axis} to work origin",
            )
        except Exception as exc:
            self.position_task = None
            self._update_task_controls()
            self._report_error("启动回工作原点失败", exc)

    def _connect(self) -> None:
        try:
            self._lock_control_panels()
            self._stop_sampler()
            self.connection_status.set("正在连接控制器")
            self.root.update_idletasks()
            info = self.controller.connect(self.ip.get().strip())
            report = ensure_ethercat_ready(
                self.controller,
                self.config.ethercat,
                self.config.axes,
                progress=self._connection_progress,
            )
            self.ethercat_reinitialized_on_connect = not report.already_ready
            bus = self.controller.read_bus_state(
                slot=self.config.ethercat.slot,
                expected_nodes=self.config.ethercat.expected_node_count,
            )
            if bus.node_count != self.config.ethercat.expected_node_count:
                raise SafetyError(
                    f"应发现 {self.config.ethercat.expected_node_count} 个 EtherCAT 节点，"
                    f"实际为 {bus.node_count}"
                )
            bad = [
                node.node
                for node in bus.nodes[: self.config.ethercat.expected_node_count]
                if not node.exists or node.communication_error or node.node_error or node.read_error
            ]
            if bad:
                raise SafetyError(f"EtherCAT 节点状态异常：{bad}")
            axes = self.controller.read_axes(self.config.axes)
            invalid_axes = [
                state.axis
                for state in axes
                if state.axis_type not in (65, 66, 67)
                or state.axis_address != state.axis + 1
                or state.drive_profile != 30
            ]
            if invalid_axes:
                raise SafetyError(f"轴映射/DRIVE_PROFILE 与固定配置不一致：{invalid_axes}")
            for axis in self.config.axes:
                parameters = self.controller.read_axis_motion_parameters(axis)
                if not math.isclose(parameters.units, 1.0, rel_tol=0.0, abs_tol=1e-6):
                    raise SafetyError(f"轴 {axis} UNITS 应为 1，实际为 {parameters.units:g}")
            self._initialize_coordinate_session(info)
            self.connection_status.set(f"已连接 {info.model} / {info.firmware}")
            self._log(
                f"连接成功：{info.model}，固件 {info.firmware}，ID {info.controller_id}；"
                f"三节点正常；总线={'已就绪，零写入' if report.already_ready else '自动初始化完成'}"
            )
            ratings = {
                axis: self.config.axis_config[axis].rated_torque_nm for axis in self.config.axes
            }
            self.sampler = TorqueSampler(
                self.controller,
                self.config.axes,
                ratings,
                interval_seconds=PLOT_SAMPLE_SECONDS,
            )
            self.telemetry.clear()
            self._last_sampler_error = ""
            self._last_sampler_error_time = 0.0
            self.sampler.start()
            self._sampler_started_time = time.monotonic()
            self._last_good_torque_frame_time = 0.0
            self.torque_stream_status.set("等待第一帧遥测数据")
            self.telemetry.set_status("等待第一帧遥测数据")
            self._refresh_axes(True)
        except Exception as exc:
            self.connection_status.set("连接失败")
            self.controller_info = None
            self.coordinate_session_ready = False
            self.ethercat_reinitialized_on_connect = False
            self._lock_control_panels()
            self._update_task_controls()
            self._stop_sampler()
            self.controller.disconnect()
            self._report_error("连接失败", exc)

    def _connection_progress(self, message: str) -> None:
        self.connection_status.set(message)
        self._log("连接流程：" + message)
        self.root.update_idletasks()

    def _disconnect(self) -> None:
        try:
            self._lock_control_panels()
            self._stop_tasks(wait=True)
            self._stop_sampler()
            if self.controller.connected:
                errors = force_safe_stop(self.controller, self.config.axes)
                if errors:
                    self._log("断开前安全停止警告：" + "；".join(errors))
                elif self.coordinate_session_ready:
                    try:
                        checkpoint = self._save_stable_coordinate_checkpoint(
                            "normal safe disconnect"
                        )
                        self._log(
                            f"安全断开前已保存坐标检查点 #{checkpoint.sequence}"
                        )
                    except Exception as exc:
                        self._log("安全断开前坐标保存失败：" + str(exc))
            self.controller.disconnect()
            self.controller_info = None
            self.coordinate_session_ready = False
            self.ethercat_reinitialized_on_connect = False
            self.connection_status.set("未连接")
            if self.coordinate_checkpoint is not None:
                self.coordinate_status.set(
                    f"已断开；本机最后检查点序号 {self.coordinate_checkpoint.sequence}，"
                    f"状态 {self.coordinate_checkpoint.phase}"
                )
            self.operation_status.set("就绪")
            self._log("已安全断开控制器")
            self._update_task_controls()
        except Exception as exc:
            self._report_error("断开失败", exc)

    def _start_position(self, direction: int | None) -> None:
        if not self._require_position_unlock() or not self._require_idle_tasks():
            return
        try:
            self._require_connected()
            axis = self._selected_axis(self.position_axis)
            config = self.config.axis_config[axis]
            cpm = self._counts_per_mm(config)
            unit = self.position_unit.get()
            value = self._float(self.position_value, "距离/位置")
            speed = self._float(self.position_speed, "速度")
            acceleration = self._float(self.position_acceleration, "加速度")
            deceleration = self._float(self.position_deceleration, "减速度")
            if unit == "mm":
                value, speed = mm_to_counts(value, cpm), mm_to_counts(speed, cpm)
                acceleration, deceleration = (
                    mm_to_counts(acceleration, cpm),
                    mm_to_counts(deceleration, cpm),
                )
            torque_guard = torque_percent_to_per_mille(
                self._float(self.position_torque_guard_percent, "力矩保护")
            )
            hold_seconds = self._float(self.position_hold_seconds, "到位保持时间")
            common = dict(
                axis=axis,
                speed=speed,
                acceleration=acceleration,
                deceleration=deceleration,
                torque_limit_per_mille=torque_guard,
                hold_seconds=hold_seconds,
                max_distance_counts=mm_to_counts(
                    self.config.position_limits.max_step_mm, cpm
                ),
                max_speed_counts_s=mm_to_counts(
                    self.config.position_limits.max_speed_mm_per_second, cpm
                ),
                max_acceleration_counts_s2=mm_to_counts(
                    self.config.position_limits.max_acceleration_mm_per_second2,
                    cpm,
                ),
            )
            if self.position_mode.get() == "相对":
                if direction not in (-1, 1):
                    raise ValueError("相对模式必须明确选择正向或负向")
                if value <= 0:
                    raise ValueError("相对步幅必须输入正数，方向由正/负按钮选择")
                distance = direction * value
                request = PositionMoveRequest(distance=distance, **common)
                direction_label = config.direction_label(direction)
                confirmation = (
                    f"轴：{axis} - {config.name}\n"
                    f"方向：{direction_label}\n"
                    f"步幅：{abs(distance):g} counts = {abs(counts_to_mm(distance, cpm)):g} mm\n"
                    f"速度：{speed:g} counts/s = {counts_to_mm(speed, cpm):g} mm/s\n"
                    f"加/减速度：{acceleration:g} / {deceleration:g} counts/s²\n"
                    f"目标：预检时最新 DPOS {direction_label} {abs(distance):g} counts\n"
                    f"实际力矩保护：{torque_guard / 10:g}%\n"
                    f"到位保持：{hold_seconds:g} s\n\n"
                    "确认机构周围无人、急停可用后继续。"
                )
                log_description = (
                    f"{direction_label} Δ={distance:g} counts "
                    f"({counts_to_mm(distance, cpm):g} mm)"
                )
            else:
                if direction is not None:
                    raise ValueError("绝对模式不使用方向按钮")
                if not self.position_coordinates_confirmed.get():
                    raise SafetyError("绝对模式必须确认当前坐标基准和软件边界")
                low = self._float(self.position_min, "绝对软件最小位置")
                high = self._float(self.position_max, "绝对软件最大位置")
                if unit == "mm":
                    low, high = mm_to_counts(low, cpm), mm_to_counts(high, cpm)
                if low >= high:
                    raise ValueError("软件最小位置必须小于最大位置")
                request = PositionMoveRequest(
                    target_position=value,
                    soft_limit_min=low,
                    soft_limit_max=high,
                    **common,
                )
                confirmation = (
                    f"轴：{axis} - {config.name}\n"
                    f"绝对目标：{value:g} counts = {counts_to_mm(value, cpm):g} mm\n"
                    f"软件边界：[{low:g}, {high:g}] counts\n"
                    f"速度：{speed:g} counts/s = {counts_to_mm(speed, cpm):g} mm/s\n"
                    f"加/减速度：{acceleration:g} / {deceleration:g} counts/s²\n"
                    f"实际力矩保护：{torque_guard / 10:g}%\n"
                    f"到位保持：{hold_seconds:g} s\n\n"
                    "实际位移将在任务预检读取最新 DPOS 后计算。当前坐标不是机械零点。\n"
                    "确认坐标基准、软件边界、机构周围无人且急停可用后继续。"
                )
                log_description = f"绝对目标={value:g} counts，边界=[{low:g}, {high:g}]"

            confirmed = messagebox.askyesno(
                "确认安全位置运动", confirmation, icon=messagebox.WARNING, parent=self.root
            )
            if not confirmed:
                self._log("用户取消了位置任务")
                return
            self._launch_position_task(
                request,
                operation_text=f"轴 {axis} 位置任务运行中",
                log_text=f"启动轴 {axis}/{config.name} 位置任务：{log_description}",
                checkpoint_reason=f"position task axis {axis}: {log_description}",
            )
        except Exception as exc:
            self.position_task = None
            self._update_task_controls()
            self._report_error("启动位置任务失败", exc)

    def _stop_position(self) -> None:
        if self.position_task is not None and self.position_task.running:
            self.position_task.stop()
            self.operation_status.set("正在停止位置任务")
            self._log("已请求停止位置任务")

    def _start_torque(self) -> None:
        if not self._require_torque_unlock() or not self._require_idle_tasks():
            return
        motion_marked = False
        try:
            self._require_connected()
            axis = self._selected_axis(self.torque_axis)
            config = self.config.axis_config[axis]
            rating = self._rated_torque(config)
            target_value = self._float(self.torque_target, "目标力矩幅值")
            if target_value <= 0:
                raise ValueError("目标力矩幅值必须为正数，输出正负方向请使用“输出方向”")
            if self.torque_unit.get() == "%":
                target_per_mille = torque_percent_to_per_mille(target_value)
            else:
                target_per_mille = torque_nm_to_per_mille(target_value, rating)
            direction_sign = 1 if self.torque_direction.get() == "+" else -1
            target_per_mille = direction_sign * abs(target_per_mille)
            max_actual = torque_percent_to_per_mille(
                self._float(self.torque_actual_guard_percent, "实际力矩保护")
            )
            cpm = self._counts_per_mm(config)
            displacement = self._float(self.torque_displacement_guard, "最大位移")
            speed = self._float(self.torque_speed_guard, "最大速度")
            if self.torque_guard_unit.get() == "mm":
                displacement, speed = (
                    mm_to_counts(displacement, cpm),
                    mm_to_counts(speed, cpm),
                )
            allow_vertical = False
            if axis == 2:
                allow_vertical = messagebox.askyesno(
                    "确认 Z 轴力矩模式",
                    "Z 轴受重力影响。软件不保证断电、防坠或抱闸控制。\n\n"
                    "确认机械支撑、防坠、急停和人员撤离均已完成，并继续？",
                    icon=messagebox.WARNING,
                    parent=self.root,
                )
                if not allow_vertical:
                    self._log("用户取消了 Z 轴力矩任务")
                    return
            request = ConstantTorqueRequest(
                axis=axis,
                target_per_mille=target_per_mille,
                max_actual_per_mille=max_actual,
                command_counts_per_motor_revolution=(
                    self._command_counts_per_motor_revolution(config)
                ),
                hold_seconds=self._float(self.torque_hold_seconds, "目标保持时间"),
                ramp_per_mille_per_second=torque_percent_to_per_mille(
                    self._float(self.torque_ramp_percent_s, "S 曲线最大升矩速率")
                ),
                torque_fall_per_mille_per_second=torque_percent_to_per_mille(
                    self._float(self.torque_fall_percent_s, "卸矩速率")
                ),
                max_displacement_counts=displacement,
                max_feedback_speed_counts_s=speed,
                rated_torque_nm=rating,
                allow_vertical_axis=allow_vertical,
                displacement_hard_limit_counts=mm_to_counts(50.0, cpm),
                feedback_speed_hard_limit_counts_s=mm_to_counts(20.0, cpm),
            )
            direction_label = config.direction_label(direction_sign)
            confirmed = messagebox.askyesno(
                "确认恒力矩 CST 输出",
                (
                    f"轴：{axis} - {config.name}\n"
                    f"方向：{direction_label}\n"
                    f"目标：{request.target_percent:+g}% = "
                    f"{request.target_newton_metre:+.5f} N·m\n"
                    f"目标保持：{request.hold_seconds:g} s（到达并确认目标后开始计时）\n"
                    f"最大位移：{counts_to_mm(request.max_displacement_counts, cpm):g} mm\n"
                    f"最大速度：{counts_to_mm(request.max_feedback_speed_counts_s, cpm):g} mm/s\n"
                    f"实际力矩保护：{request.max_actual_per_mille / 10:g}%\n\n"
                    "保持期间输出的是恒定电机转矩命令，不是力传感器恒力闭环。"
                    "确认末端弹簧、行程、急停和人员撤离后继续。"
                ),
                icon=messagebox.WARNING,
                parent=self.root,
            )
            if not confirmed:
                self._log("用户取消了恒力矩任务")
                return
            self._mark_coordinate_motion_started(
                f"constant torque task axis {axis}"
            )
            motion_marked = True
            self.torque_task = ConstantTorqueTask(
                self.controller,
                request,
                on_sample=lambda sample: self.events.put(("torque_sample", sample)),
                on_finished=lambda result: self.events.put(("torque_finished", result)),
            )
            self._update_task_controls()
            self.torque_task.start()
            self.operation_status.set(f"轴 {axis} 恒力矩任务运行中")
            self._log(
                f"启动轴 {axis}/{config.name} 恒力矩任务：{request.target_percent:+g}% = "
                f"{request.target_newton_metre:.5f} N·m，力矩保护 {max_actual / 10:g}%，"
                f"目标保持 {request.hold_seconds:g}s，"
                f"位移保护 {counts_to_mm(request.max_displacement_counts, cpm):g} mm，"
                f"硬限速 {request.internal_speed_limit_rpm} rpm / "
                f"0x607F={request.max_profile_velocity_raw}"
            )
        except Exception as exc:
            self.torque_task = None
            if motion_marked:
                self._recover_stable_checkpoint_after_task(
                    "torque task failed to start"
                )
            self._update_task_controls()
            self._report_error("启动力矩任务失败", exc)

    def _stop_torque(self) -> None:
        if self.torque_task is not None and self.torque_task.running:
            self.torque_task.stop()
            self.operation_status.set("正在清零并停止力矩任务")
            self._log("已请求恒力矩任务立即清零并清理")
            return
        if self.controller.connected:
            self._software_stop_all()

    def _software_stop_all(self) -> None:
        if not self.controller.connected:
            return
        self._stop_tasks(wait=False)
        errors = force_safe_stop(self.controller, self.config.axes)
        if errors:
            self._log("软件安全停止存在错误：" + "；".join(errors))
            messagebox.showwarning("安全停止未完全成功", "\n".join(errors), parent=self.root)
        else:
            self._log("三轴已请求力矩归零、CANCEL(2)、去使能和 WDOG=0")
        self.operation_status.set("已执行软件安全停止")

    def _refresh_axes(self, report_errors: bool) -> None:
        if not self.controller.connected or self._task_active():
            return
        for axis in self.config.axes:
            try:
                config = self.config.axis_config[axis]
                state = self.controller.read_axis(axis, config.rated_torque_nm)
                self._upsert_axis_state(state)
            except Exception as exc:
                if report_errors:
                    self._report_error(f"读取轴 {axis} 失败", exc)

    def _upsert_axis_state(self, state: AxisState) -> None:
        axis = state.axis
        self._latest_axis_states[axis] = state
        config = self.config.axis_config[axis]
        cpm = self._counts_per_mm(config)
        torque_text = "--"
        if state.torque is not None:
            nm = state.torque.newton_metre
            if nm is None:
                nm = torque_per_mille_to_nm(
                    state.torque.per_mille, self._rated_torque(config)
                )
            torque_text = f"{state.torque.percent:+.1f}% / {nm:+.4f} N·m"
        values = (
            f"{config.name}({axis})",
            f"{state.axis_type}/{state.drive_profile}",
            "是" if state.enabled else "否",
            f"{state.command_position:.0f} / {counts_to_mm(state.command_position, cpm):.4f}",
            f"{state.feedback_position:.0f} / {counts_to_mm(state.feedback_position, cpm):.4f}",
            f"{state.feedback_speed:.1f} / {counts_to_mm(state.feedback_speed, cpm):.4f}",
            torque_text,
        )
        iid = str(axis)
        if self.axis_tree.exists(iid):
            self.axis_tree.item(iid, values=values)
        else:
            self.axis_tree.insert("", tk.END, iid=iid, values=values)

    def _maybe_checkpoint_idle_coordinates(self, now: float) -> None:
        if (
            now < self._next_coordinate_checkpoint
            or not self.controller.connected
            or not self.coordinate_session_ready
            or self._task_active()
        ):
            return
        self._next_coordinate_checkpoint = (
            now + COORDINATE_CHECKPOINT_INTERVAL_SECONDS
        )
        checkpoint = self.coordinate_checkpoint
        if checkpoint is None:
            return
        if checkpoint.phase != PHASE_STABLE:
            try:
                saved = self._save_stable_coordinate_checkpoint_with_retry(
                    "idle reconciliation after completed task",
                    attempts=1,
                    retry_delay_seconds=0.0,
                )
            except Exception as exc:
                self._next_coordinate_checkpoint = now + 5.0
                self.coordinate_status.set(
                    "等待三轴稳定后自动修复运动中检查点：" + str(exc)
                )
            else:
                self._log(
                    f"三轴空闲稳定后已自动修复检查点 #{saved.sequence}"
                )
            return
        try:
            states = tuple(
                self._latest_axis_states[axis] for axis in self.config.axes
            )
        except KeyError:
            return
        if any(
            state.enabled
            or not state.idle
            or state.status_word != 0
            for state in states
        ):
            return
        if checkpoint_matches_states(
            checkpoint,
            states,
            tolerance_counts=COORDINATE_TOLERANCE_COUNTS,
        ):
            return
        try:
            saved = self._save_stable_coordinate_checkpoint(
                "idle coordinates changed while connected"
            )
        except Exception as exc:
            self._next_coordinate_checkpoint = now + 5.0
            self.coordinate_status.set("空闲坐标自动保存失败：" + str(exc))
            self._log("空闲坐标自动保存失败：" + str(exc))
        else:
            self._log(f"检测到空闲坐标变化，已保存检查点 #{saved.sequence}")

    def _poll_ui(self) -> None:
        self._drain_events()
        self._drain_sampler()
        self.telemetry.redraw()
        now = time.monotonic()
        if self.controller.connected and not self._task_active() and now >= self._next_status_refresh:
            self._refresh_axes(False)
            self._next_status_refresh = now + self.config.poll_interval_ms / 1000.0
        self._maybe_checkpoint_idle_coordinates(now)
        if (
            self.sampler is not None
            and self.sampler.running
            and self._last_good_torque_frame_time == 0.0
            and now - self._sampler_started_time > 1.0
        ):
            self.torque_stream_status.set("采样线程运行，但尚无有效数据")
            self.telemetry.set_status("尚无有效数据，请查看操作日志", error=True)
        self.root.after(PLOT_RENDER_MS, self._poll_ui)

    def _drain_events(self) -> None:
        while True:
            try:
                kind, payload = self.events.get_nowait()
            except Empty:
                return
            if kind == "position_sample":
                self._upsert_axis_state(payload.axis_state)
                self._show_task_drive_torque(
                    payload.axis_state.axis,
                    payload.drive_state.actual_torque_per_mille,
                )
                self.operation_status.set(
                    f"位置：{payload.phase}，0x6077 力矩峰值 "
                    f"{payload.max_abs_torque_per_mille / 10:.1f}%"
                )
            elif kind == "torque_sample":
                self._show_task_drive_torque(
                    payload.axis_state.axis,
                    payload.drive_state.actual_torque_per_mille,
                )
                dac = self._format_per_mille(payload.controller_dac_per_mille)
                target = self._format_per_mille(payload.drive_target_per_mille)
                actual = self._format_per_mille(payload.drive_state.actual_torque_per_mille)
                fast = self._format_per_mille(payload.fast_actual_per_mille)
                hold = ""
                if payload.target_reached:
                    hold = (
                        f" | 保持 {payload.hold_elapsed_seconds:.2f}s"
                        if payload.hold_remaining_seconds is None
                        else (
                            f" | 保持 {payload.hold_elapsed_seconds:.2f}s，"
                            f"剩余 {payload.hold_remaining_seconds:.2f}s"
                        )
                    )
                detail = f" | {payload.message}" if payload.message else ""
                self.operation_status.set(
                    f"力矩：{payload.phase} | 命令 {payload.commanded_per_mille:+d}‰ | "
                    f"DAC {dac} | 0x6071 {target} | 0x6077 {actual} | 快速API {fast}"
                    f"{hold}{detail}"
                )
            elif kind == "position_finished":
                self._finish_position(payload)
            elif kind == "torque_finished":
                self._finish_torque(payload)

    def _drain_sampler(self) -> None:
        if self.sampler is None:
            return
        for frame in self.sampler.drain():
            if frame.error:
                now = time.monotonic()
                if frame.error != self._last_sampler_error or now - self._last_sampler_error_time > 5.0:
                    self._log("实时遥测采样：" + frame.error)
                    self._last_sampler_error = frame.error
                    self._last_sampler_error_time = now
                active_axis = self._active_task_axis()
                if active_axis is None:
                    failure_text = "遥测读取失败：" + frame.error
                else:
                    axis_name = self.config.axis_config[active_axis].name
                    failure_text = (
                        f"遥测读取失败；任务轴 {axis_name} 的力矩仍由 0x6077 更新："
                        + frame.error
                    )
                self.torque_stream_status.set(failure_text)
                self.telemetry.set_status(failure_text, error=True)
                for axis in self.config.axes:
                    if axis == active_axis:
                        continue
                    config = self.config.axis_config[axis]
                    self.live_torque[axis].set(f"{config.name}: 读取失败")
                continue
            active_axis = self._active_task_axis()
            excluded = set() if active_axis is None else {active_axis}
            self.telemetry.add_frame(frame, exclude_torque_axes=excluded)
            self._last_good_torque_frame_time = time.monotonic()
            stream_text = (
                f"采样正常 #{frame.sequence} | 读取 {frame.read_duration_seconds * 1000:.1f} ms"
            )
            if active_axis is not None:
                axis_name = self.config.axis_config[active_axis].name
                stream_text += f" | 任务轴 {axis_name}=0x6077，其余=GetDriveTorque"
            self.torque_stream_status.set(stream_text)
            self.telemetry.set_status(stream_text)
            for axis, reading in frame.readings.items():
                if axis == active_axis:
                    continue
                config = self.config.axis_config[axis]
                if reading.newton_metre is None:
                    self.live_torque[axis].set(
                        f"{config.name}: {reading.per_mille:+d}‰（缺少额定转矩，无法换算 N·m）"
                    )
                else:
                    self.live_torque[axis].set(
                        f"{config.name}: {reading.newton_metre:+.5f} N·m  "
                        f"({reading.percent:+.1f}%, {reading.per_mille:+d}‰)"
                    )

    def _finish_position(self, result: PositionMoveResult) -> None:
        if result.succeeded:
            movement_text = ""
            if result.before_axis is not None and result.movement_axis is not None:
                delta = (
                    result.movement_axis.feedback_position - result.before_axis.feedback_position
                )
                cpm = self._counts_per_mm(self.config.axis_config[result.request.axis])
                movement_text = (
                    f"，反馈位移 {delta:g} counts ({counts_to_mm(delta, cpm):g} mm)"
                )
            message = (
                f"位置任务完成，用时 {result.elapsed_seconds:.2f}s，"
                f"力矩峰值 {result.max_abs_torque_per_mille / 10:.1f}%{movement_text}"
            )
        else:
            message = "位置任务停止/失败：" + (result.failure or "未知原因")
            if result.cleanup_errors:
                message += "；清理错误：" + "；".join(result.cleanup_errors)
        self._log(message)
        self.operation_status.set(message)
        self._recover_stable_checkpoint_after_task(
            "position task finished safely"
            if result.succeeded
            else "position task stopped and cleanup completed"
        )
        self.position_task = None
        self._update_task_controls()
        self._refresh_axes(False)

    def _finish_torque(self, result: ConstantTorqueResult) -> None:
        if result.succeeded:
            dac = self._format_per_mille(result.target_controller_dac_per_mille)
            target = self._format_per_mille(result.target_drive_target_per_mille)
            message = (
                f"恒力矩任务完成并恢复 CSP，用时 {result.elapsed_seconds:.2f}s，"
                f"任务限速 {result.request.internal_speed_limit_rpm} rpm / "
                f"0x607F={result.request.max_profile_velocity_raw}；"
                f"目标命令链路已验证：DAC={dac}、0x6071={target}；"
                f"目标保持 {result.hold_elapsed_seconds:.2f}s，正常平滑卸矩完成；"
                f"0x6077 峰值 {result.max_abs_actual_per_mille / 10:.1f}%，"
                f"GetDriveTorque 峰值 {result.max_abs_fast_actual_per_mille / 10:.1f}%"
            )
        else:
            message = "恒力矩任务停止/失败：" + (result.failure or "未知原因")
            if result.cleanup_errors:
                message += "；清理错误：" + "；".join(result.cleanup_errors)
        self._log(message)
        self.operation_status.set(message)
        self._recover_stable_checkpoint_after_task(
            "constant torque task finished safely"
            if result.succeeded
            else "constant torque task stopped and cleanup completed"
        )
        self.torque_task = None
        self._update_task_controls()
        self._refresh_axes(False)

    def _show_task_drive_torque(self, axis: int, per_mille: int | None) -> None:
        if per_mille is None:
            return
        config = self.config.axis_config[axis]
        rating = self._rated_torque(config)
        newton_metre = torque_per_mille_to_nm(per_mille, rating)
        self.telemetry.add_torque_sample(axis, time.monotonic(), newton_metre)
        self.live_torque[axis].set(
            f"{config.name}: {newton_metre:+.5f} N·m  "
            f"({per_mille / 10:+.1f}%, {per_mille:+d}‰，来源 0x6077)"
        )

    def _active_task_axis(self) -> int | None:
        if self.position_task is not None:
            return self.position_task.request.axis
        if self.torque_task is not None:
            return self.torque_task.request.axis
        return None

    @staticmethod
    def _format_per_mille(value: float | int | None) -> str:
        if value is None:
            return "--"
        number = float(value)
        return f"{number:+.1f}‰" if not number.is_integer() else f"{int(number):+d}‰"

    def _stop_tasks(self, *, wait: bool) -> None:
        tasks = [task for task in (self.position_task, self.torque_task) if task is not None]
        for task in tasks:
            task.stop()
        if wait:
            for task in tasks:
                task.join(3.0)

    def _stop_sampler(self) -> None:
        if self.sampler is not None:
            self.sampler.stop()
            self.sampler.join(1.0)
            self.sampler = None
        self._sampler_started_time = 0.0
        self._last_good_torque_frame_time = 0.0
        self.torque_stream_status.set("采样未启动")
        if hasattr(self, "telemetry"):
            self.telemetry.clear()
            self.telemetry.set_status("采样未启动")

    def _reset_telemetry_plots(self, *, log: bool = True) -> None:
        self.telemetry.clear()
        if self.sampler is not None and self.sampler.running:
            text = "曲线已清空；位置仍按编码器绝对 MPOS 绘制"
        else:
            text = "采样未启动"
        self.telemetry.set_status(text)
        if log:
            self._log(text)

    def _require_idle_tasks(self) -> bool:
        if self.position_task is not None:
            self._report_error("任务冲突", ZMotionError("位置任务仍在运行"))
            return False
        if self.torque_task is not None:
            self._report_error("任务冲突", ZMotionError("力矩任务仍在运行"))
            return False
        return True

    def _require_position_unlock(self) -> bool:
        if self.position_armed.get():
            return True
        messagebox.showwarning(
            "位置控制已锁定",
            "请在位置输入面板下确认急停、硬限位、轴映射、行程和机械防护。",
            parent=self.root,
        )
        return False

    def _require_torque_unlock(self) -> bool:
        if self.torque_armed.get():
            return True
        messagebox.showwarning(
            "力矩控制已锁定",
            "请在力矩输入面板下确认急停、力矩/速度/位移保护、机械支撑和人员撤离。",
            parent=self.root,
        )
        return False

    def _task_active(self) -> bool:
        return self.position_task is not None or self.torque_task is not None

    def _update_task_controls(self) -> None:
        if not hasattr(self, "position_negative_button"):
            return
        task_active = self._task_active()
        state = tk.DISABLED if task_active else tk.NORMAL
        self.position_negative_button.configure(state=state)
        self.position_positive_button.configure(state=state)
        self.position_absolute_button.configure(state=state)
        self.torque_start_button.configure(state=state)
        if not hasattr(self, "coordinate_set_origin_button"):
            return
        connected_idle = self.controller.connected and not task_active
        self.coordinate_set_origin_button.configure(
            state=tk.NORMAL if connected_idle else tk.DISABLED
        )
        checkpoint = self.coordinate_checkpoint
        can_restore = (
            connected_idle
            and not self.coordinate_session_ready
            and checkpoint is not None
            and checkpoint.phase == PHASE_STABLE
            and self.coordinate_restore_confirmed.get()
        )
        self.coordinate_restore_button.configure(
            state=tk.NORMAL if can_restore else tk.DISABLED
        )
        can_adopt_current = (
            connected_idle
            and not self.coordinate_session_ready
            and checkpoint is not None
            and checkpoint.phase == PHASE_MOTION_IN_PROGRESS
        )
        self.coordinate_adopt_button.configure(
            state=tk.NORMAL if can_adopt_current else tk.DISABLED
        )
        can_repair_offset = (
            connected_idle
            and not self.coordinate_session_ready
            and checkpoint is not None
            and checkpoint.phase == PHASE_MOTION_IN_PROGRESS
            and checkpoint.origin_defined
            and self.coordinate_offset_repair_confirmed.get()
        )
        self.coordinate_offset_repair_button.configure(
            state=tk.NORMAL if can_repair_offset else tk.DISABLED
        )
        can_return = (
            connected_idle
            and self.coordinate_session_ready
            and checkpoint is not None
            and checkpoint.phase == PHASE_STABLE
            and checkpoint.origin_defined
        )
        self.coordinate_return_button.configure(
            state=tk.NORMAL if can_return else tk.DISABLED
        )

    def _lock_control_panels(self) -> None:
        self.position_armed.set(False)
        self.position_coordinates_confirmed.set(False)
        self.coordinate_restore_confirmed.set(False)
        self.coordinate_offset_repair_confirmed.set(False)
        self.torque_armed.set(False)

    def _require_connected(self) -> None:
        if not self.controller.connected:
            raise ZMotionError("控制器未连接")

    def _axis_config(self, variable: tk.StringVar) -> AxisConfig:
        return self.config.axis_config[self._selected_axis(variable)]

    def _selected_axis(self, variable: tk.StringVar) -> int:
        try:
            return self.axis_selections[variable.get()]
        except KeyError as exc:
            raise ValueError(f"未知轴选择：{variable.get()!r}") from exc

    @staticmethod
    def _counts_per_mm(config: AxisConfig) -> float:
        if config.counts_per_mm is None:
            raise ValueError(f"轴 {config.axis} 未配置 counts_per_mm")
        return config.counts_per_mm

    @staticmethod
    def _command_counts_per_motor_revolution(config: AxisConfig) -> float:
        if config.command_counts_per_motor_revolution is None:
            raise ValueError(f"轴 {config.axis} 未配置 command_counts_per_motor_revolution")
        return config.command_counts_per_motor_revolution

    @staticmethod
    def _rated_torque(config: AxisConfig) -> float:
        if config.rated_torque_nm is None:
            raise ValueError(f"轴 {config.axis} 未配置额定转矩")
        return config.rated_torque_nm

    @staticmethod
    def _float(variable: tk.StringVar, name: str) -> float:
        text = variable.get().strip()
        if not text:
            raise ValueError(f"{name} 不能为空")
        value = float(text)
        if not math.isfinite(value):
            raise ValueError(f"{name} 必须是有限数值")
        return value

    def _report_error(self, title: str, exc: Exception) -> None:
        self._log(f"{title}：{exc}")
        messagebox.showerror(title, str(exc), parent=self.root)

    def _log(self, message: str) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, time.strftime("%H:%M:%S ") + message + "\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _on_close(self) -> None:
        try:
            self._stop_tasks(wait=True)
            self._stop_sampler()
            if self.controller.connected:
                errors = force_safe_stop(self.controller, self.config.axes)
                if not errors and self.coordinate_session_ready:
                    try:
                        checkpoint = self._save_stable_coordinate_checkpoint(
                            "normal application close"
                        )
                        self._log(
                            f"关闭软件前已保存坐标检查点 #{checkpoint.sequence}"
                        )
                    except Exception as exc:
                        self._log("关闭软件前坐标保存失败：" + str(exc))
            self.controller.close()
        finally:
            self.root.destroy()


def main() -> None:
    root = tk.Tk()
    MotionControlUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
